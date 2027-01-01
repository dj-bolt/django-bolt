//! Snapshot ordinary Python scalar values without retaining mutable inputs.

use super::plan::Kind;
use chrono::{DateTime, Duration, NaiveDate, NaiveDateTime, NaiveTime, Utc};
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::sync::PyOnceLock;
use pyo3::types::{
    PyBool, PyDate, PyDateTime, PyDelta, PyFloat, PyInt, PyString, PyTime, PyTimeAccess, PyTuple,
    PyType, PyTzInfo, PyTzInfoAccess,
};

pub(super) fn string<'a>(value: &'a Bound<'_, PyAny>) -> Option<&'a str> {
    // Let Django handle lone surrogates and PostgreSQL's rejection of NUL.
    let text = value.cast_exact::<PyString>().ok()?.to_str().ok()?;
    (!text.contains('\0')).then_some(text)
}

// UUID is a Python class with two slots. Read and write the standard slots
// directly so a replacement constructor or descriptor cannot run user code.
struct UuidSlots {
    class: Py<PyType>,
    create: Py<PyAny>,
    read_int: Py<PyAny>,
    write_int: Py<PyAny>,
    read_safe: Py<PyAny>,
    write_safe: Py<PyAny>,
    states: [Py<PyAny>; 3],
}

fn uuid_slots(py: Python<'_>) -> PyResult<&'static UuidSlots> {
    static SLOTS: PyOnceLock<UuidSlots> = PyOnceLock::new();
    SLOTS.get_or_try_init(py, || {
        let module = py.import("uuid")?;
        let class = module.getattr("UUID")?.cast_into_exact::<PyType>()?;
        let attrs = class.getattr("__dict__")?;
        let descriptor = py.import("types")?.getattr("MemberDescriptorType")?;
        let slot = |name: &str| -> PyResult<_> {
            let member = attrs.get_item(name)?;
            if !member.is_exact_instance(&descriptor)
                || !member.getattr("__objclass__")?.is(&class)
                || member.getattr("__name__")?.extract::<String>()? != name
            {
                return Err(PyTypeError::new_err("Nonstandard UUID slots"));
            }
            Ok(member)
        };
        let safety = module.getattr("SafeUUID")?.getattr("__members__")?;
        let int = slot("int")?;
        let safe = slot("is_safe")?;
        Ok(UuidSlots {
            read_int: int.getattr("__get__")?.unbind(),
            write_int: int.getattr("__set__")?.unbind(),
            read_safe: safe.getattr("__get__")?.unbind(),
            write_safe: safe.getattr("__set__")?.unbind(),
            states: [
                safety.get_item("unknown")?.unbind(),
                safety.get_item("safe")?.unbind(),
                safety.get_item("unsafe")?.unbind(),
            ],
            create: py.get_type::<PyAny>().getattr("__new__")?.unbind(),
            class: class.unbind(),
        })
    })
}

#[derive(Eq)]
pub(super) struct Uuid {
    bytes: [u8; 16],
    safety: usize,
}

// PostgreSQL and UUID.__eq__ ignore the generator's safety metadata.
impl PartialEq for Uuid {
    fn eq(&self, other: &Self) -> bool {
        self.bytes == other.bytes
    }
}

impl std::hash::Hash for Uuid {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.bytes.hash(state);
    }
}

impl Uuid {
    fn read(value: &Bound<'_, PyAny>) -> Option<Self> {
        let py = value.py();
        let slots = uuid_slots(py).ok()?;
        if !value.is_exact_instance(slots.class.bind(py)) {
            return None;
        }
        let number = slots.read_int.bind(py).call1((value,)).ok()?;
        let n = number.cast_exact::<PyInt>().ok()?.extract::<u128>().ok()?;
        let state = slots.read_safe.bind(py).call1((value,)).ok()?;
        let safety = slots.states.iter().position(|s| state.is(s.bind(py)))?;
        Some(Self {
            bytes: n.to_be_bytes(),
            safety,
        })
    }

    fn python<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let slots = uuid_slots(py)?;
        let value = slots.create.bind(py).call1((slots.class.bind(py),))?;
        let safety = slots.states[self.safety].bind(py);
        let n = u128::from_be_bytes(self.bytes);
        slots.write_int.bind(py).call1((&value, n))?;
        slots.write_safe.bind(py).call1((&value, safety))?;
        Ok(value)
    }
}

// ABI3 builds of PyO3 cache classes from datetime on first use. Libraries
// that freeze the clock can replace those classes with Python subclasses.
#[cfg(Py_LIMITED_API)]
fn standard_datetime(py: Python<'_>) -> bool {
    static CHECKED: PyOnceLock<()> = PyOnceLock::new();
    CHECKED
        .get_or_try_init(py, || {
            let public = py.import("datetime")?;
            let builtin = py.import("_datetime")?;
            for name in [
                "date",
                "datetime",
                "time",
                "timedelta",
                "timezone",
                "tzinfo",
            ] {
                if !public.getattr(name)?.is(builtin.getattr(name)?) {
                    return Err(PyTypeError::new_err("Nonstandard datetime class"));
                }
            }
            // Another caller might already have initialized PyO3's caches.
            if !py.get_type::<PyDate>().is(builtin.getattr("date")?)
                || !py.get_type::<PyDateTime>().is(builtin.getattr("datetime")?)
                || !py.get_type::<PyTime>().is(builtin.getattr("time")?)
                || !py.get_type::<PyDelta>().is(builtin.getattr("timedelta")?)
                || !py.get_type::<PyTzInfo>().is(builtin.getattr("tzinfo")?)
                || !PyTzInfo::utc(py)?.is(builtin.getattr("UTC")?)
            {
                return Err(PyTypeError::new_err("Nonstandard cached datetime class"));
            }
            Ok(())
        })
        .is_ok()
}

// A subclass can override the constructor, comparison, or is_finite().
pub(super) fn decimal_type(py: Python<'_>) -> PyResult<&Bound<'_, PyType>> {
    static DECIMAL: PyOnceLock<Py<PyType>> = PyOnceLock::new();
    let class = DECIMAL.get_or_try_init(py, || -> PyResult<_> {
        let ty = py
            .import("_decimal")?
            .dict()
            .as_any()
            .get_item("Decimal")?
            .cast_into_exact::<PyType>()?;
        let finite = ty.getattr("__dict__")?.get_item("is_finite")?;
        let descriptor = py.import("types")?.getattr("MethodDescriptorType")?;
        if !finite.is_exact_instance(&descriptor)
            || !finite.getattr("__objclass__")?.is(&ty)
            || finite.getattr("__name__")?.extract::<String>()? != "is_finite"
            || !ty.is(py.import("decimal")?.dict().as_any().get_item("Decimal")?)
        {
            return Err(PyTypeError::new_err("Nonstandard Decimal class"));
        }
        Ok(ty.unbind())
    })?;
    Ok(class.bind(py))
}

// Keep immutable inputs for replay and the first scale and sign for binding.
// IN uses Python numeric equality. The snapshot itself compares by identity.
pub(super) struct Decimal {
    original: Py<PyAny>,
    pub(super) bound: Py<PyAny>,
}

impl Decimal {
    fn read(value: &Bound<'_, PyAny>) -> Option<Self> {
        let class = decimal_type(value.py()).ok()?;
        let bound = if value.is_exact_instance_of::<PyInt>() {
            class.call1((value,)).ok()?
        } else if value.is_exact_instance(class)
            && value.call_method0("is_finite").ok()?.is_truthy().ok()?
        {
            value.clone()
        } else {
            return None;
        };
        Some(Self {
            original: value.clone().unbind(),
            bound: bound.unbind(),
        })
    }
}

impl Eq for Decimal {}

impl PartialEq for Decimal {
    fn eq(&self, other: &Self) -> bool {
        self.original.is(&other.original)
    }
}

impl std::hash::Hash for Decimal {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.original.as_ptr().hash(state);
    }
}

/// A datetime in a named or fixed time zone. Python compares the instants,
/// so the snapshot keeps the original object and compares by identity.
pub(super) struct Zoned(Py<PyAny>);

impl Zoned {
    /// A custom tzinfo can run code. Accept only the two stock classes.
    fn read(value: &Bound<'_, PyDateTime>, zone: &Bound<'_, PyTzInfo>) -> Option<Self> {
        static ZONES: PyOnceLock<[Py<PyType>; 2]> = PyOnceLock::new();
        let py = value.py();
        let classes = ZONES
            .get_or_try_init(py, || -> PyResult<_> {
                let class = |module: &str, name: &str| {
                    Ok::<_, PyErr>(
                        py.import(module)?
                            .getattr(name)?
                            .cast_into_exact::<PyType>()?,
                    )
                };
                Ok([
                    class("zoneinfo", "ZoneInfo")?.unbind(),
                    class("datetime", "timezone")?.unbind(),
                ])
            })
            .ok()?;
        classes
            .iter()
            .any(|class| zone.is_exact_instance(class.bind(py)))
            .then(|| Self(value.clone().into_any().unbind()))
    }
}

impl Eq for Zoned {}

impl PartialEq for Zoned {
    fn eq(&self, other: &Self) -> bool {
        self.0.is(&other.0)
    }
}

impl std::hash::Hash for Zoned {
    fn hash<H: std::hash::Hasher>(&self, state: &mut H) {
        self.0.as_ptr().hash(state);
    }
}

/// Tell if a value of a resolved lookup has a type that Scalar can read.
/// Scalar::read() then checks it against the kind of the column.
pub(super) fn immutable(value: &Bound<'_, PyAny>) -> bool {
    value.is_exact_instance_of::<PyDateTime>()
        || value.is_exact_instance_of::<PyDate>()
        || value.is_exact_instance_of::<PyTime>()
        || value.is_exact_instance_of::<PyDelta>()
        || decimal_type(value.py()).is_ok_and(|class| value.is_exact_instance(class))
        || uuid_slots(value.py())
            .is_ok_and(|slots| value.is_exact_instance(slots.class.bind(value.py())))
}

#[derive(PartialEq, Eq, Hash)]
pub(super) enum Scalar {
    Null,
    Bool(bool),
    Int(i64),
    Float(u64),
    Decimal(Decimal),
    Text(String),
    Uuid(Uuid),
    Date(NaiveDate),
    DateTime(DateTime<Utc>),
    Zoned(Zoned),
    NaiveDateTime(NaiveDateTime),
    Time(NaiveTime),
    Duration(Duration),
}

impl Scalar {
    pub(super) fn read(kind: Kind, value: &Bound<'_, PyAny>) -> Option<Self> {
        if value.is_none() {
            return Some(Self::Null);
        }
        match kind {
            Kind::Other => None,
            Kind::Decimal => Decimal::read(value).map(Self::Decimal),
            Kind::Uuid => Uuid::read(value).map(Self::Uuid),
            #[cfg(Py_LIMITED_API)]
            Kind::Date | Kind::DateTime | Kind::NaiveDateTime | Kind::Time | Kind::Duration
                if !standard_datetime(value.py()) =>
            {
                None
            }
            Kind::Time => {
                let time = value.cast_exact::<PyTime>().ok()?;
                // PyO3 discards both the fold and the time zone when it reads NaiveTime.
                if time.get_fold() || time.get_tzinfo().is_some() {
                    return None;
                }
                time.extract().ok().map(Self::Time)
            }
            Kind::Duration => value
                .cast_exact::<PyDelta>()
                .ok()?
                .extract()
                .ok()
                .map(Self::Duration),
            Kind::DateTime | Kind::NaiveDateTime => {
                let dt = value.cast_exact::<PyDateTime>().ok()?;
                let zone = dt.get_tzinfo();
                let utc = PyTzInfo::utc(value.py()).ok()?;
                // Check identity first. A custom tzinfo can run code even during equality.
                if let Some(tz) = &zone
                    && !tz.is(utc)
                {
                    // Without USE_TZ, Django makes each aware value naive.
                    return (kind == Kind::DateTime)
                        .then(|| Zoned::read(dt, tz).map(Self::Zoned))
                        .flatten();
                }
                if dt.get_fold() {
                    return None;
                }
                match zone {
                    Some(_) => dt.extract().ok().map(Self::DateTime),
                    // With USE_TZ, Django warns and interprets naive values in local time.
                    None if kind == Kind::NaiveDateTime => {
                        dt.extract().ok().map(Self::NaiveDateTime)
                    }
                    _ => None,
                }
            }
            Kind::Date => value
                .cast_exact::<PyDate>()
                .ok()?
                .extract()
                .ok()
                .map(Self::Date),
            text if text.is_text() => Some(Self::Text(string(value)?.to_owned())),
            Kind::Bool => Some(Self::Bool(value.cast_exact::<PyBool>().ok()?.is_true())),
            Kind::Float => {
                let n = value.cast_exact::<PyFloat>().ok()?.value();
                n.is_finite().then(|| Self::Float(n.to_bits()))
            }
            _ => {
                // Django can simplify an out-of-range integer comparison to a constant.
                let n = value.cast_exact::<PyInt>().ok()?.extract::<i64>().ok()?;
                let fits = match kind {
                    Kind::Int2 | Kind::SmallAuto => i16::try_from(n).is_ok(),
                    Kind::Int4 | Kind::Auto => i32::try_from(n).is_ok(),
                    Kind::Positive2 => n >= 0 && i16::try_from(n).is_ok(),
                    Kind::Positive4 => n >= 0 && i32::try_from(n).is_ok(),
                    Kind::Positive8 => n >= 0,
                    Kind::Int8 | Kind::BigAuto => true,
                    _ => unreachable!(),
                };
                fits.then_some(Self::Int(n))
            }
        }
    }

    /// Bind a scalar with the same PostgreSQL type as Django's output field.
    /// Keep the original Python type separately for Query replay.
    pub(super) fn bind<'py>(
        &self,
        kind: Kind,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = integers.py();
        match self {
            Self::Int(n) => {
                let width = match kind {
                    Kind::Int2 | Kind::Positive2 => 0,
                    Kind::Int4 | Kind::Positive4 => 1,
                    Kind::Int8 | Kind::Positive8 => 2,
                    Kind::Float => return Ok(PyFloat::new(py, *n as f64).into_any()),
                    _ => return self.python(py),
                };
                integers.get_borrowed_item(width)?.call1((*n,))
            }
            Self::Decimal(amount) => Ok(amount.bound.clone_ref(py).into_bound(py)),
            _ => self.python(py),
        }
    }

    pub(super) fn python<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        Ok(match self {
            Self::Zoned(value) => value.0.clone_ref(py).into_bound(py),
            Self::Null => py.None().into_bound(py),
            Self::Bool(b) => PyBool::new(py, *b).to_owned().into_any(),
            Self::Int(n) => n.into_pyobject(py)?.into_any(),
            Self::Float(bits) => PyFloat::new(py, f64::from_bits(*bits)).into_any(),
            Self::Text(s) => PyString::new(py, s).into_any(),
            Self::Decimal(n) => n.original.clone_ref(py).into_bound(py),
            Self::Uuid(id) => id.python(py)?,
            Self::Date(day) => day.into_pyobject(py)?.into_any(),
            Self::DateTime(dt) => dt.into_pyobject(py)?.into_any(),
            Self::NaiveDateTime(dt) => dt.into_pyobject(py)?.into_any(),
            Self::Time(time) => time.into_pyobject(py)?.into_any(),
            Self::Duration(duration) => duration.into_pyobject(py)?.into_any(),
        })
    }
}
