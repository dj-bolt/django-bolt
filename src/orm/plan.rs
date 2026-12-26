//! Resolve Django field names and build the logical plan for a read.
//! Builders validate operations as they arrive. Terminals use a read-only view
//! of the same plan, so a count or first never changes a shared QuerySet.

use super::annotations::Annotations;
use super::expressions::Expression;
use super::value::string;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyTuple, PyType};
use std::collections::HashMap;
use std::ops::Range;
use std::sync::Arc;

use super::joins::Joins;
use super::summary::Summary;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Kind {
    Int2,
    Int4,
    Int8,
    Auto,
    SmallAuto,
    BigAuto,
    Positive2,
    Positive4,
    Positive8,
    Text,
    /// A TextField is not a CharField. Django checks this for mixed types.
    LongText,
    Slug,
    Email,
    Url,
    /// Text that a file field stores.
    File,
    Bool,
    Float,
    Decimal,
    Time,
    Duration,
    Date,
    DateTime,
    NaiveDateTime,
    Uuid,
    Other,
}

impl Kind {
    const NAMES: [(&'static str, Self); 25] = [
        ("int2", Self::Int2),
        ("int4", Self::Int4),
        ("int8", Self::Int8),
        ("smallauto", Self::SmallAuto),
        ("auto", Self::Auto),
        ("bigauto", Self::BigAuto),
        ("positive2", Self::Positive2),
        ("positive4", Self::Positive4),
        ("positive8", Self::Positive8),
        ("text", Self::Text),
        ("longtext", Self::LongText),
        ("slug", Self::Slug),
        ("email", Self::Email),
        ("url", Self::Url),
        ("file", Self::File),
        ("bool", Self::Bool),
        ("float", Self::Float),
        ("decimal", Self::Decimal),
        ("time", Self::Time),
        ("duration", Self::Duration),
        ("date", Self::Date),
        ("datetime", Self::DateTime),
        ("naive_datetime", Self::NaiveDateTime),
        ("uuid", Self::Uuid),
        ("other", Self::Other),
    ];

    /// Read the name that Python gives to a field class.
    pub(super) fn parse(name: &str) -> Option<Self> {
        let (_, kind) = Self::NAMES.iter().find(|(key, _)| *key == name)?;
        Some(*kind)
    }

    pub(super) fn name(self) -> &'static str {
        let (name, _) = Self::NAMES
            .iter()
            .find(|(_, kind)| *kind == self)
            .expect("each kind has a name");
        name
    }

    /// The name of the output field that has the same lookups.
    pub(super) fn lookup_name(self) -> &'static str {
        if self.is_integer() && self != Self::Int8 {
            Self::Int4.name()
        } else {
            self.name()
        }
    }

    pub(super) fn is_text(self) -> bool {
        matches!(
            self,
            Self::Text | Self::LongText | Self::Slug | Self::Email | Self::Url | Self::File
        )
    }

    pub(super) fn is_auto(self) -> bool {
        matches!(self, Self::Auto | Self::SmallAuto | Self::BigAuto)
    }

    pub(super) fn is_integer(self) -> bool {
        matches!(
            self,
            Self::Int2
                | Self::Int4
                | Self::Int8
                | Self::Auto
                | Self::SmallAuto
                | Self::BigAuto
                | Self::Positive2
                | Self::Positive4
                | Self::Positive8
        )
    }

    pub(super) fn supports(self, function: Function) -> bool {
        let number = self.is_integer() || matches!(self, Self::Float | Self::Decimal);
        match self {
            _ if matches!(function, Function::Spread(_)) => number,
            // The driver needs no converter for the items.
            _ if function == Function::ArrayList => number || self.is_text() || self == Self::Bool,
            _ if function == Function::StringList => self.is_text(),
            Self::Date | Self::DateTime | Self::NaiveDateTime => function.compares(),
            text if text.is_text() => function.compares(),
            Self::Bool | Self::Uuid | Self::Other => function == Function::Count,
            Self::Float | Self::Decimal | Self::Time | Self::Duration => true,
            integer => integer.is_integer(),
        }
    }
}

#[derive(Clone, Debug)]
pub(super) struct Field {
    pub name: String,
    pub attname: String,
    pub column: String,
    pub kind: Kind,
    pub nullable: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Op {
    Eq,
    Gt,
    Gte,
    Lt,
    Lte,
    In,
    InOrNull,
    Range,
    IsNull,
    IsNotNull,
    True,
    False,
    StartsWith,
    Contains,
    EndsWith,
    IExact,
    IStartsWith,
    IContains,
    IEndsWith,
    Regex,
    IRegex,
}

impl Op {
    /// The operator of a comparison with an expression.
    pub(super) fn comparison(self) -> Option<&'static str> {
        match self {
            Self::Eq => Some(" = "),
            Self::Gt => Some(" > "),
            Self::Gte => Some(" >= "),
            Self::Lt => Some(" < "),
            Self::Lte => Some(" <= "),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Connector {
    And,
    Or,
    Xor,
}

#[derive(Clone, Debug)]
pub(super) enum Predicate {
    Comparison(Box<super::operand::Operand>),
    Exists(Box<super::joins::Exclusion>),
    Subquery(Box<super::query::Existence>),
    Test {
        field: usize,
        transform: Option<super::temporal::Transform>,
        op: Op,
        values: Range<usize>,
        guard: bool,
    },
    Group {
        negated: bool,
        connector: Connector,
        children: Vec<Predicate>,
    },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Terminal<'a> {
    All,
    First,
    Last,
    Get,
    Count,
    Exists,
    Summary(&'a Summary),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Function {
    Count,
    Sum,
    Average,
    Minimum,
    Maximum,
    /// STDDEV_POP, STDDEV_SAMP, VAR_POP and VAR_SAMP have the types of AVG.
    Spread(&'static str),
    StringList,
    ArrayList,
}

impl Function {
    pub fn parse(name: &str, distinct: bool) -> Option<Self> {
        match name {
            "COUNT" => Some(Self::Count),
            "SUM" => Some(Self::Sum),
            "AVG" => Some(Self::Average),
            "MIN" if !distinct => Some(Self::Minimum),
            "MAX" if !distinct => Some(Self::Maximum),
            "STDDEV_POP" if !distinct => Some(Self::Spread("STDDEV_POP")),
            "STDDEV_SAMP" if !distinct => Some(Self::Spread("STDDEV_SAMP")),
            "VAR_POP" if !distinct => Some(Self::Spread("VAR_POP")),
            "VAR_SAMP" if !distinct => Some(Self::Spread("VAR_SAMP")),
            "STRING_AGG" => Some(Self::StringList),
            "ARRAY_AGG" => Some(Self::ArrayList),
            _ => None,
        }
    }

    /// The type of the result. None rejects the type of the operand.
    pub fn output(self, input: Kind) -> Option<Kind> {
        if !input.supports(self) {
            return None;
        }
        Some(match self {
            Self::Count => Kind::Int4,
            Self::Average | Self::Spread(_) if input.is_integer() => Kind::Float,
            Self::StringList => Kind::LongText,
            // No other type describes an array.
            Self::ArrayList => Kind::Other,
            _ => input,
        })
    }

    /// These functions accept each type that has an order.
    fn compares(self) -> bool {
        matches!(self, Self::Count | Self::Minimum | Self::Maximum)
    }

    /// These functions accept a delimiter or an ORDER BY.
    pub fn is_list(self) -> bool {
        matches!(self, Self::StringList | Self::ArrayList)
    }

    pub fn sql(self) -> &'static str {
        match self {
            Self::Count => "COUNT",
            Self::Sum => "SUM",
            Self::Average => "AVG",
            Self::Minimum => "MIN",
            Self::Maximum => "MAX",
            Self::Spread(name) => name,
            Self::StringList => "STRING_AGG",
            Self::ArrayList => "ARRAY_AGG",
        }
    }
}

/// How the caller wrote a key of order_by().
#[derive(Clone, Debug)]
pub(super) enum Source {
    Name,
    /// An F(). Django does not follow the ordering of a relation, and it does
    /// not resolve an annotation again.
    Reference,
    Expression(Arc<Expression>),
    /// The key "?". Django ignores reverse() for it.
    Random,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Nulls {
    First,
    Last,
}

#[derive(Clone, Debug)]
pub(super) struct Order {
    // Only an explicit key can refer to an alias in the outer SELECT.
    // Related Meta.ordering resolves columns on the joined table.
    pub(super) name: Option<String>,
    /// This index has no column for an expression.
    pub(super) field: usize,
    pub(super) descending: bool,
    pub(super) source: Source,
    pub(super) nulls: Option<Nulls>,
}

impl Order {
    pub(super) fn new(name: Option<String>, field: usize, descending: bool) -> Self {
        Self {
            name,
            field,
            descending,
            source: Source::Name,
            nulls: None,
        }
    }

    fn unnamed(source: Source) -> Self {
        Self {
            source,
            ..Self::new(None, usize::MAX, false)
        }
    }

    pub(super) fn is_name(&self) -> bool {
        matches!(self.source, Source::Name)
    }

    pub(super) fn expression(&self) -> Option<&Arc<Expression>> {
        match &self.source {
            Source::Expression(expr) => Some(expr),
            _ => None,
        }
    }

    /// Tell if this key is a column or an annotation.
    pub(super) fn has_field(&self) -> bool {
        matches!(self.source, Source::Name | Source::Reference)
    }

    pub(super) fn direction(&self, reverse: bool, sql: &mut String) {
        let reverse = reverse && !matches!(self.source, Source::Random);
        sql.push_str(if self.descending ^ reverse {
            " DESC"
        } else {
            " ASC"
        });
        sql.push_str(match self.nulls {
            None => "",
            Some(nulls) if (nulls == Nulls::First) ^ reverse => " NULLS FIRST",
            Some(_) => " NULLS LAST",
        });
    }
}

/// Select the release behavior once, when Django supplies model metadata.
/// A new series must pass the upstream parity suite before it can use this compiler.
#[derive(Clone, Debug)]
pub(super) struct Features {
    pub exclude_null_in: bool,
    pub quote_join_aliases: bool,
    pub bind_null_update: bool,
    pub distinct_first_position: bool,
    pub propagate_combined_ordering: bool,
    /// Django 5.2 leaves a space before the missing ORDER BY of a list.
    pub pad_lists: bool,
    respect_cleared_ordering: bool,
    preserve_group_ordering_in_count: bool,
    pub cast_case_default: bool,
}

impl Features {
    fn for_django(version: (u8, u8)) -> Option<Self> {
        match version {
            (5, 2) | (6, 0) => Some(Self {
                cast_case_default: version != (5, 2),
                exclude_null_in: false,
                quote_join_aliases: false,
                bind_null_update: false,
                distinct_first_position: false,
                propagate_combined_ordering: false,
                pad_lists: version == (5, 2),
                respect_cleared_ordering: false,
                preserve_group_ordering_in_count: false,
            }),
            (6, 1) => Some(Self {
                cast_case_default: true,
                exclude_null_in: true,
                quote_join_aliases: true,
                bind_null_update: true,
                distinct_first_position: true,
                propagate_combined_ordering: true,
                pad_lists: false,
                respect_cleared_ordering: true,
                preserve_group_ordering_in_count: true,
            }),
            _ => None,
        }
    }
}

#[derive(Clone, Debug)]
pub(super) struct Schema {
    pub features: Features,
    pub fields: Vec<Field>,
    pub(super) names: HashMap<String, usize>,
    pub(super) joins: Option<Arc<Joins>>,
    /// The qualifier of the root columns, and the text of the root in FROM.
    pub(super) table: String,
    pub(super) source: String,
    /// The alias prefix of a subquery, and the same schema with such aliases.
    pub(super) prefix: Option<(char, usize)>,
    pub(super) scopes: super::scope::Scopes,
    pub(super) columns: Vec<String>,
    pub(super) all: String,
    pub(super) pk_order: Order,
    pub(super) ordering: Vec<Order>,
}

impl Schema {
    pub fn new(
        table: String,
        fields: Vec<Field>,
        pk: usize,
        ordering: Vec<String>,
        version: (u8, u8),
    ) -> Option<Self> {
        let features = Features::for_django(version)?;
        // A quoted identifier can contain spaces. Exclude quotes and driver placeholders.
        let safe = |name: &str| !name.is_empty() && !name.contains(['"', '%', '\0']);
        if !safe(&table) || pk >= fields.len() {
            return None;
        }
        let table = format!(r#""{table}""#);
        let mut names = HashMap::with_capacity(fields.len() + 1);
        names.insert("pk".into(), pk);
        let mut columns = Vec::with_capacity(fields.len());
        for (i, field) in fields.iter().enumerate() {
            if !safe(&field.column) {
                return None;
            }
            columns.push(format!(r#"{table}."{}""#, field.column));
            for name in [&field.name, &field.attname] {
                if name.is_empty()
                    || name.contains("__")
                    || !name.chars().all(|c| c == '_' || c.is_alphanumeric())
                    || names
                        .insert(name.clone(), i)
                        .is_some_and(|previous| previous != i)
                {
                    return None;
                }
            }
        }
        let mut schema = Self {
            features,
            fields,
            names,
            joins: None,
            source: table.clone(),
            table,
            prefix: None,
            scopes: Default::default(),
            all: columns.join(", "),
            columns,
            pk_order: Order::new(Some("pk".into()), pk, false),
            ordering: vec![],
        };
        schema.ordering = schema.orders(ordering, None)?;
        Some(schema)
    }

    pub fn find(&self, name: &str) -> Option<usize> {
        self.names.get(name).copied()
    }

    pub(super) fn orders(
        &self,
        keys: Vec<String>,
        annotations: Option<&Annotations>,
    ) -> Option<Vec<Order>> {
        keys.into_iter()
            .map(|key| {
                let descending = key.starts_with('-');
                let name = key.strip_prefix('-').unwrap_or(&key);
                let field = self.find(name).or_else(|| annotations?.find(name))?;
                // Ordering by the relation can import the related model's ordering.
                let relation = self
                    .fields
                    .get(field)
                    .is_some_and(|attr| attr.name != attr.attname && name == attr.name);
                if !self
                    .joins
                    .as_ref()
                    .map_or(!relation, |joins| joins.can_order(name, relation))
                {
                    return None;
                }
                Some(Order::new(Some(name.into()), field, descending))
            })
            .collect()
    }
}

#[derive(Debug, Clone)]
pub(super) struct Projection {
    pub(super) names: Vec<String>,
    pub(super) fields: Vec<usize>,
}

#[derive(Default, Clone)]
pub(super) struct Select {
    /// values() retains joins requested by earlier projections, even if
    /// the columns themselves no longer appear in SELECT.
    pub(super) retained_joins: u64,
    pub(super) annotations: Option<Arc<Annotations>>,
    pub(super) projection: Option<Arc<Projection>>,
    /// The columns of the model rows after only() or defer().
    pub(super) loaded: Option<Arc<[usize]>>,
    /// The columns of select_related() after only() or defer().
    pub(super) related: Option<Arc<str>>,
    /// An empty list selects distinct rows. A nonempty list selects the
    /// first row per set of PostgreSQL DISTINCT ON fields.
    pub(super) distinct: Option<Arc<[usize]>>,
    ordering: Option<Arc<[Order]>>,
    pub(super) reversed: bool,
    pub(super) low: usize,
    pub(super) high: Option<usize>,
    /// Django put a node that matches no rows in the WHERE clause.
    pub(super) empty: bool,
    /// An operand of a combined query names every column.
    pub(super) operand: bool,
    /// Render WHERE 0 = 1 instead of no statement.
    pub(super) keep_empty: bool,
}

/// The position of the alias col1, col2, ... that Django gives to an unnamed column.
pub(super) fn implicit_position(name: &str, width: usize) -> Option<usize> {
    let suffix = name.strip_prefix("col")?;
    let index = suffix.parse::<usize>().ok()?.checked_sub(1)?;
    (!suffix.starts_with(['0', '+']) && index < width).then_some(index)
}

impl Select {
    fn selected_field(&self, schema: &Schema, name: &str) -> Option<usize> {
        schema.find(name).or_else(|| {
            let annotations = self.annotations.as_ref()?;
            let field = annotations.find(name)?;
            annotations.visible(field).then_some(field)
        })
    }

    pub fn project(&mut self, schema: &Schema, names: Vec<String>) -> Option<()> {
        let mut fields = Vec::with_capacity(names.len());
        for (i, name) in names.iter().enumerate() {
            let field = self.selected_field(schema, name)?;
            // Django creates new aliases for duplicate values_list() columns.
            if names[..i].contains(name) {
                return None;
            }
            fields.push(field);
        }
        if let Some(annotations) = &mut self.annotations {
            Arc::make_mut(annotations).mask(schema, &fields, self.projection.is_none());
        }
        if let Some(joins) = &schema.joins {
            self.retained_joins |= joins.projection(self);
        }
        self.projection = Some(Arc::new(Projection { names, fields }));
        self.order_by_selected(schema);
        Some(())
    }

    pub fn related_columns<'a>(&'a self, joins: &'a Joins) -> &'a str {
        self.related.as_deref().unwrap_or(&joins.related_columns)
    }

    pub fn reverse(&mut self) -> Option<()> {
        if self.is_sliced() {
            return None;
        }
        self.reversed = !self.reversed;
        Some(())
    }

    pub fn order_by(&mut self, schema: &Schema, keys: Vec<String>) -> Option<()> {
        if self.is_sliced() {
            return None;
        }
        self.ordering = Some(schema.orders(keys, self.annotations.as_deref())?.into());
        self.order_by_selected(schema);
        Some(())
    }

    /// Read the keys of order_by(). A key that is not a string is a tuple of
    /// its expression, its direction and its position for nulls.
    pub fn order_by_expressions(
        &mut self,
        schema: &Schema,
        keys: &Bound<'_, PyTuple>,
        q_cls: &Bound<'_, PyType>,
    ) -> Option<()> {
        if self.is_sliced() {
            return None;
        }
        let empty = Annotations::default();
        let annotations = self.annotations.as_deref().unwrap_or(&empty);
        let mut order = Vec::with_capacity(keys.len());
        for key in keys {
            let Ok(key) = key.cast_exact::<PyTuple>() else {
                let key = string(&key)?;
                if key == "?" {
                    order.push(Order::unnamed(Source::Random));
                } else {
                    order.extend(schema.orders(vec![key.to_owned()], Some(annotations))?);
                }
                continue;
            };
            let tree = key.get_item(0).ok()?;
            let tree = tree.cast_exact::<PyTuple>().ok()?;
            let mut item = if string(&tree.get_item(0).ok()?)? == "F" {
                let name = tree.get_item(1).ok()?;
                let name = string(&name)?;
                let field = schema.find(name).or_else(|| annotations.find(name))?;
                Order {
                    source: Source::Reference,
                    ..Order::new(Some(name.into()), field, false)
                }
            } else {
                let expr = annotations.expression(schema, Some(q_cls), tree, false)?;
                // Django adds a cast to a constant.
                if expr.literal_only() || expr.contains_aggregate() {
                    return None;
                }
                Order::unnamed(Source::Expression(expr))
            };
            item.descending = key.get_item(1).ok()?.cast_exact::<PyBool>().ok()?.is_true();
            let nulls = key.get_item(2).ok()?;
            item.nulls = match nulls.is_none() {
                true => None,
                false if string(&nulls)? == "first" => Some(Nulls::First),
                false => Some(Nulls::Last),
            };
            order.push(item);
        }
        if order.iter().any(|key| key.expression().is_some()) {
            // Only the compiler of annotations binds the values of an expression.
            self.annotations.get_or_insert_with(Arc::default);
        }
        self.ordering = Some(order.into());
        self.order_by_selected(schema);
        Some(())
    }

    /// The expressions of ORDER BY.
    pub fn ordered_expressions(&self) -> impl Iterator<Item = &Arc<Expression>> {
        self.ordering
            .iter()
            .flat_map(|order| order.iter().filter_map(Order::expression))
    }

    /// Tell if each key of order_by() is a string.
    pub fn orders_by_name(&self) -> bool {
        self.ordering
            .as_ref()
            .is_none_or(|order| order.iter().all(Order::is_name))
    }

    pub fn set_ordering(&mut self, order: Vec<Order>) {
        self.ordering = Some(order.into());
    }

    /// Django sorts by a selected column if its name is a key of ORDER BY.
    /// A filter can join the table of that column again.
    fn order_by_selected(&mut self, schema: &Schema) {
        let Some(joins) = schema.joins.as_ref().filter(|joins| joins.repeats()) else {
            return;
        };
        let Some(order) = &mut self.ordering else {
            return;
        };
        for key in Arc::make_mut(order) {
            let Some(name) = key.name.as_ref().filter(|_| joins.path(key.field) != 0) else {
                continue;
            };
            let selected = self.projection.as_ref().and_then(|p| {
                let index = p.names.iter().position(|selected| selected == name)?;
                Some(p.fields[index])
            });
            if let Some(field) = selected.or_else(|| schema.find(name)) {
                key.field = field;
            }
        }
    }

    /// Django resolves the names of ORDER BY and DISTINCT ON at compilation.
    /// They then use the newest alias of a join that a filter repeats.
    pub fn follow_joins(&mut self, joins: &Joins, expanded: &Schema) -> Option<()> {
        let target = expanded.joins.as_ref()?;
        if let Some(order) = &mut self.ordering {
            for key in Arc::make_mut(order) {
                if key
                    .expression()
                    .is_some_and(|expr| target.is_many(expr.paths))
                {
                    return None;
                }
                if joins.path(key.field) != 0 {
                    key.field = joins.newest(key.field, target)?;
                }
            }
            self.order_by_selected(expanded);
        }
        if let Some(fields) = &mut self.distinct {
            for field in Arc::make_mut(fields) {
                if joins.path(*field) != 0 {
                    *field = joins.newest(*field, target)?;
                }
            }
        }
        Some(())
    }

    pub fn distinct(&mut self, schema: &Schema, names: Vec<String>) -> Option<()> {
        if self.is_sliced() {
            return None;
        }
        let fields = names
            .iter()
            .map(|name| self.selected_field(schema, name))
            .collect::<Option<Vec<_>>>()?;
        self.distinct = Some(fields.into());
        Some(())
    }

    pub fn distinct_on(&self) -> bool {
        self.distinct
            .as_ref()
            .is_some_and(|fields| !fields.is_empty())
    }

    pub fn keep_columns(&self, terminal: Terminal) -> bool {
        // Query.exists() normally selects a constant. A slice still needs
        // the original distinct rows to apply its offset correctly.
        match terminal {
            Terminal::Count | Terminal::Summary(_) => false,
            Terminal::Exists => self.distinct.is_some() && self.is_sliced(),
            _ => true,
        }
    }

    pub fn slice(&mut self, low: usize, high: Option<usize>) -> Option<()> {
        let mut stop = self.high;
        if let Some(high) = high {
            let end = self.low.checked_add(high)?;
            stop = Some(end.min(stop.unwrap_or(end)));
        }
        self.low = self.low.checked_add(low)?.min(stop.unwrap_or(usize::MAX));
        self.high = stop;
        Some(())
    }

    fn grouped(&self) -> bool {
        self.annotations
            .as_ref()
            .is_some_and(|a| a.groups.as_ref().is_some_and(|g| !g.is_empty()))
    }

    pub fn reset_ordering(&mut self, keep_default: bool) {
        self.ordering = (!keep_default).then(Arc::default);
    }

    pub fn explicit_ordering(&self) -> bool {
        self.ordering.is_some()
    }

    /// Django can serve first() from a populated cache if it needn't reorder.
    pub fn first_from_cache(&self, schema: &Schema) -> bool {
        self.high == Some(self.low)
            || self.ordering.as_ref().map_or_else(
                || !self.grouped() && !schema.ordering.is_empty(),
                |order| !order.is_empty() || schema.features.respect_cleared_ordering,
            )
    }

    /// Tell if Django does not send a statement, before it checks the lookups.
    pub fn is_empty(&self) -> bool {
        self.empty || self.high == Some(self.low)
    }

    pub fn is_sliced(&self) -> bool {
        self.low != 0 || self.high.is_some()
    }

    pub fn orders<'a>(&'a self, schema: &'a Schema, terminal: Terminal) -> Option<&'a [Order]> {
        let order = self.ordering.as_deref().unwrap_or_else(|| {
            if self.grouped() {
                &[]
            } else {
                &schema.ordering
            }
        });
        // Django selects these keys of a DISTINCT query, and it groups by them.
        let grouped = self
            .annotations
            .as_ref()
            .is_some_and(|a| a.groups.is_some());
        if (grouped || self.distinct.is_some()) && !order.iter().all(Order::has_field) {
            return None;
        }
        match terminal {
            Terminal::Exists => Some(&[]),
            // For model rows Django clears ordering when group_by is True.
            // A values() projection fixes the group keys, so ordering can add more.
            Terminal::Count | Terminal::Summary(_)
                if self.projection.is_some()
                    && schema.features.preserve_group_ordering_in_count
                    && self.annotations.as_ref().is_some_and(|a| {
                        // Django compares the expression with the reference and keeps it.
                        a.groups.as_ref().is_some_and(|groups| {
                            order.iter().any(|key| {
                                !key.is_name()
                                    || !groups.contains(&key.field)
                                    || a.group_reference(key.field)
                            })
                        })
                    }) =>
            {
                // Django compares each OrderBy with the group keys.
                order.iter().all(Order::is_name).then_some(order)
            }
            Terminal::Count | Terminal::Get | Terminal::Summary(_)
                if !self.is_sliced() && !self.distinct_on() =>
            {
                Some(&[])
            }
            Terminal::Last if self.is_sliced() => None,
            Terminal::First | Terminal::Last if order.is_empty() => {
                if self.first_from_cache(schema) {
                    Some(&[])
                } else if self
                    .annotations
                    .as_ref()
                    .and_then(|a| a.groups.as_ref())
                    .is_some_and(|groups| !groups.contains(&schema.pk_order.field))
                {
                    // first()/last() on unordered groups without the primary key raise.
                    None
                } else if self.is_sliced() {
                    // Django rejects a new ORDER BY after slicing.
                    None
                } else {
                    Some(std::slice::from_ref(&schema.pk_order))
                }
            }
            _ => Some(order),
        }
    }
}
