//! Split annotation filters using Django's WhereNode.split_having_qualify
//! rules. Keep the original Q tree intact for replay and join promotion.

use super::annotations::Annotations;
use super::plan::{Connector, Predicate};

pub(super) static OMITTED: Predicate = Predicate::Group {
    negated: false,
    connector: Connector::And,
    children: Vec::new(),
};

#[derive(Default)]
pub(super) enum Split {
    #[default]
    Where,
    Having,
    Both(Box<(Predicate, Predicate)>),
}

impl Split {
    pub fn clause<'a>(&'a self, original: &'a Predicate, having: bool) -> &'a Predicate {
        match (self, having) {
            (Self::Where, false) | (Self::Having, true) => original,
            (Self::Both(parts), false) => &parts.0,
            (Self::Both(parts), true) => &parts.1,
            _ => &OMITTED,
        }
    }
}

fn aggregate(node: &Predicate, annotations: &Annotations) -> bool {
    match node {
        Predicate::Exists(_) | Predicate::Subquery(_) => false,
        Predicate::Comparison(test) => {
            matches!(&test.rhs, super::operand::Rhs::Expression(expr) if expr.contains_aggregate())
                || annotations
                    .get(test.field)
                    .is_some_and(|a| a.function.is_some())
        }
        Predicate::Test { field, .. } => annotations
            .get(*field)
            .is_some_and(|a| a.function.is_some()),
        Predicate::Group { children, .. } => children.iter().any(|c| aggregate(c, annotations)),
    }
}

/// Only effective conjunctions can be split. Disjunctions (including XOR)
/// must remain connected if any child is an aggregate.
fn split(node: &Predicate, annotations: &Annotations, inverted: bool) -> Split {
    let Predicate::Group {
        negated,
        connector,
        children,
    } = node
    else {
        return if aggregate(node, annotations) {
            Split::Having
        } else {
            Split::Where
        };
    };
    let inverted = inverted ^ negated;
    if !matches!(
        (*connector, inverted),
        (Connector::And, false) | (Connector::Or, true)
    ) {
        return if aggregate(node, annotations) {
            Split::Having
        } else {
            Split::Where
        };
    }

    // Reuse the entire original subtree while all children belong in one
    // clause. The first mixed pair is the only point that needs a copy.
    let mut before = Vec::new();
    let mut after = Vec::new();
    let mut whole = Some(Split::Where);
    for (index, child) in children.iter().enumerate() {
        let part = split(child, annotations, inverted);
        if let Some(previous) = &whole {
            if index == 0 && !matches!(part, Split::Both(_)) {
                whole = Some(part);
                continue;
            }
            if matches!(
                (previous, &part),
                (Split::Where, Split::Where) | (Split::Having, Split::Having)
            ) {
                continue;
            }
            let prefix = if matches!(previous, Split::Having) {
                &mut after
            } else {
                &mut before
            };
            prefix.extend_from_slice(&children[..index]);
            whole = None;
        }
        match part {
            Split::Where => before.push(child.clone()),
            Split::Having => after.push(child.clone()),
            Split::Both(parts) => {
                let (left, right) = *parts;
                before.push(left);
                after.push(right);
            }
        }
    }
    whole.unwrap_or_else(|| {
        let group = |children| Predicate::Group {
            negated: *negated,
            connector: *connector,
            children,
        };
        Split::Both(Box::new((group(before), group(after))))
    })
}

pub(super) fn partition(node: &Predicate, annotations: &Annotations) -> Split {
    split(node, annotations, false)
}
