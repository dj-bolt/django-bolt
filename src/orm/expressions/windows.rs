//! Render a window from trusted names. _orm_windows.describe() reads its parts.

use super::super::plan::Kind;
use super::functions::{Key, Parts};
use super::{Expression, groups};
use pyo3::prelude::*;
use pyo3::types::{PyAny, PyTuple};
use std::sync::Arc;

type Tree<'py> = Bound<'py, PyTuple>;
/// The tag, the function, the partition, the keys of the order and the frame.
type Input<'py> = (
    Bound<'py, PyAny>,
    Tree<'py>,
    Vec<Tree<'py>>,
    Vec<(Tree<'py>, Option<bool>)>,
    Option<(String, Option<i64>, Option<i64>)>,
);

/// The part of a window between its parentheses.
pub(in crate::orm) struct Window<'py> {
    pub function: Tree<'py>,
    partition: Vec<Arc<Expression>>,
    order: Vec<Key>,
    frame: Option<String>,
}

fn bound(value: Option<i64>, unbounded: &str) -> String {
    match value {
        None => format!("UNBOUNDED {unbounded}"),
        Some(0) => "CURRENT ROW".to_owned(),
        Some(value) if value < 0 => format!("{} PRECEDING", value.unsigned_abs()),
        Some(value) => format!("{value} FOLLOWING"),
    }
}

/// Django raises an error for the other limits.
fn frame(name: &str, start: Option<i64>, end: Option<i64>) -> Option<String> {
    let valid = match name {
        "ROWS" => start.zip(end).is_none_or(|(start, end)| start <= end),
        "RANGE" => [start, end].iter().all(|value| value.unwrap_or(0) == 0),
        _ => false,
    };
    let (start, end) = (bound(start, "PRECEDING"), bound(end, "FOLLOWING"));
    valid.then(|| format!("{name} BETWEEN {start} AND {end}"))
}

impl<'py> Window<'py> {
    pub fn parse(
        tree: &Tree<'py>,
        read: impl Fn(&Tree<'py>) -> Option<Arc<Expression>>,
    ) -> Option<Self> {
        let (_, function, partition, order, limits) = tree.extract::<Input<'py>>().ok()?;
        let order = order
            .iter()
            .map(|(tree, descending)| Some((read(tree)?, *descending)));
        Some(Self {
            function,
            partition: partition.iter().map(&read).collect::<Option<_>>()?,
            order: order.collect::<Option<_>>()?,
            frame: match limits {
                Some((name, start, end)) => Some(frame(&name, start, end)?),
                None => None,
            },
        })
    }

    /// Write the window after its function. Django groups by its partition and its order only.
    pub fn over(&self, function: &Expression) -> Option<Arc<Expression>> {
        let mut parts = Parts::new("");
        parts.operand("", function)?;
        parts.text(" OVER (");
        for (i, item) in self.partition.iter().enumerate() {
            parts.operand(if i == 0 { "PARTITION BY " } else { ", " }, item)?;
        }
        if !self.partition.is_empty() && !self.order.is_empty() {
            parts.text(" ");
        }
        parts.order(&self.order)?;
        if let Some(frame) = &self.frame {
            if !self.partition.is_empty() || !self.order.is_empty() {
                parts.text(" ");
            }
            parts.text(frame);
        }
        parts.text(")");
        let keys = self
            .partition
            .iter()
            .chain(self.order.iter().map(|(key, _)| key));
        parts.groups = Some(keys.flat_map(Expression::group_keys).cloned().collect());
        parts.finish(function.kind?, function.output)
    }
}

/// A function that only a window can use.
pub(in crate::orm) struct Call {
    pub expression: Arc<Expression>,
    /// The operand that supplies the type of the result.
    pub source: Option<Arc<Expression>>,
}

impl Call {
    pub fn parse<'py>(
        name: &str,
        args: &Tree<'py>,
        read: impl Fn(&Tree<'py>) -> Option<Arc<Expression>>,
    ) -> Option<Self> {
        let args = args
            .iter()
            .map(|arg| read(arg.cast_exact::<PyTuple>().ok()?))
            .collect::<Option<Vec<_>>>()?;
        let first = || args.first().cloned();
        let (kind, source) = match (name, args.len()) {
            ("ROW_NUMBER" | "RANK" | "DENSE_RANK", 0) | ("NTILE", 1) => (Kind::Int4, None),
            ("PERCENT_RANK" | "CUME_DIST", 0) => (Kind::Float, None),
            ("FIRST_VALUE" | "LAST_VALUE", 1) | ("NTH_VALUE", 2) | ("LAG" | "LEAD", 2 | 3) => {
                (args[0].kind?, first())
            }
            _ => return None,
        };
        let mut parts = Parts::new("");
        parts.text(name);
        parts.text("(");
        for (i, arg) in args.iter().enumerate() {
            parts.operand(if i == 0 { "" } else { ", " }, arg)?;
        }
        parts.text(")");
        parts.groups = groups(args.iter());
        Some(Self {
            expression: parts.finish(kind, source.as_ref().and_then(|source| source.output))?,
            source,
        })
    }
}
