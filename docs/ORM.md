# Maintain the PostgreSQL query builder

Django owns the public `QuerySet`, database routing, field behavior, transactions and exception types.
Bolt can replace query construction, compilation and row processing for supported reads and writes.
Each stage can defer to Django. The [user guide](src/topics/async-orm.md#build-a-query-on-the-event-loop) lists the supported operations.

## Follow a query

| Stage | Entry point | Responsibility |
| --- | --- | --- |
| Start a QuerySet | `python/django_bolt/_orm_native.py` | Install hooks only for enabled loop reads. Keep public methods and Django's lazy evaluation. |
| Describe a model | `_orm_schema.py`, `_orm_hooks.py`, `src/orm/guard.rs` | Share field metadata and an empty plan. Check live hooks and lookup registrations. |
| Build a plan | `src/orm/plan.rs`, `predicate.rs`, `value.rs` | Resolve columns, copy mutable inputs, preserve null semantics and record the original operations. |
| Resolve relationships | `_orm_relations.py`, `src/orm/joins.rs` | Map relation paths to tables and columns. Preserve alias scope, nullability, join promotion and ordering. |
| Resolve expressions | `_orm_expressions.py`, `src/orm/expressions.rs`, `annotations.rs`, `annotated_sql.rs` | Resolve field references, aliases, output types, groups, aggregate filters and HAVING. |
| Compile a write | `_orm_native_writes.py`, `src/orm/writes.rs` | Reuse the predicate compiler. Keep Django's field preparation, conflict rules, routing and transaction boundaries. |
| Compile a terminal operation | `src/orm/query.rs`, `sql.rs`, `_orm_postgres.py` | Check the actual backend. Return SQL, separate bound values and a description of the result. |
| Check Django SQL | `_orm_eligibility.py`, `_orm_contrib.py` | Check the resolved query and live hooks. Let Django compile eligible SQL on the caller loop. |
| Execute the statement | `async_orm.py`, `_orm_transaction.py` | Use the existing pool or the transaction's connection. Preserve logging, cancellation and cursor ownership. |
| Build results | `_orm_rows.py`, `src/orm/rows.rs` | Use decoded values. Preserve Django's model state, row class, result cache and prefetch behavior. |

A QuerySet branch shares immutable steps with its parent. Its filter values belong to the branch.
The process can retain up to 128 model schemas. Eviction leaves existing plans valid.
A separate cache holds up to 128 relation graphs. Each graph can include up to 64 joins.
Check the live field and relation hooks after a cache hit.
A plan can have up to 64 operations. Django handles a longer chain.

The Django compiler can reuse a separate cache of SELECT templates.
PostgreSQL can also prepare a statement on a physical connection.
The native compiler needs neither cache. None of these caches store query results.

## Preserve result and transaction semantics

Resolve the Django connection wrapper for each operation, after routing.
Keep it with the pool for that operation only.
Never store a request's wrapper in the shared pool or the query plan.
A worker that runs a custom decoder needs its own wrapper.

Resolve adapter and field rules before you send SQL. Apply converters in the final column order.
Django selects the root columns first, then the annotations, then the related columns.
Build the selected objects and set the relation caches before you expose the result.
If a hook changes during I/O, give Django the fetched rows.
A loop transaction cannot transfer its connection to a synchronous hook.

Check optional PostgreSQL classes only after the application imports them.
An import can register new lookups on core Django fields.
Use `sql_only` for resolved SELECTs when a Django thread still owns the results.
Check array elements and cast parameters before moving compilation to the loop.
Keep the stricter checks for direct reads, parameters and writes.

Keep the observation of short queries separate from compilation.
Each pool stores up to 128 SQL fingerprints to schedule repeated reads.
It can share a pipeline after two short samples.
Errors, cancellation and long waits can remove the preference.
Never use a timing observation to change the SQL, parameter binding or result.

## Extend the supported subset

1. Start with an ordinary QuerySet on the supported Django releases.
   Compare the SQL, parameter types, results and exceptions on PostgreSQL.
2. Check the corresponding methods in Django's `db/models/query.py`, `db/models/sql/query.py`, `lookups.py` and `db/models/sql/compiler.py`.
   Check the PostgreSQL backend for casts, operators and connection features.
3. Represent the operation in the plan. Keep identifier resolution separate from parameter binding.
   Check overrides before deferring a call that Django would make immediately.
4. Test the same query after an unsupported operation and after access to `queryset.query`.
   Django must be able to extend the query and use the original filter values.
   Keep a partial schema away from operations that return all columns.
5. Verify execution through the existing pool. Cover an empty result, cancellation, transactions and both cursor binding modes.
   Never retry a statement once the driver may have sent it.
6. Check model hooks and converters. If a receiver connects during a read, process the fetched rows only once.
   Keep a transaction on its own connection.

## Check a new Django release

Unknown Django series use Django's compiler. Compare the upstream implementation before adding a series to `Features::for_django`.
Keep version differences in that feature map where possible. For example, Django 6.1 changed how negated membership handles a nullable column.

Run the upstream tests with the matching Django installation and a disposable PostgreSQL server.
The harness checks the source archive against `uv.lock` or the pinned release hashes in `scripts/django_orm_parity.py`.
The `--native`, `--transactions` and `--postgres` selections also support Django 5.2.20 and 6.0.11.
Use PostgreSQL 17 for `--postgres` on Django 5.2.20. Two upstream index tests can raise `KeyError: 'type'` on PostgreSQL 18 before Bolt loads.
Review each expected query count when Django changes a test.

```bash
python scripts/django_orm_parity.py --native
python scripts/django_orm_parity.py --native --standalone --compiler --server-binding --writes
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --models
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --extended
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --extra
python scripts/django_orm_parity.py --transactions --standalone --server-binding --writes
python scripts/django_orm_parity.py --postgres --standalone --server-binding --writes
```

The native suite checks successful compilation, execution and row processing.
For writes, it matches the SQL of the native compiler to the statement that the driver executes.
As a negative control, add `--disable-native` to a `--native` command. The coverage checks must fail.
The broader suites compare Django's test outcomes and count operations on the loop.
A query can run on the loop even when Django compiles it.
The transaction suite runs setup, each test and cleanup on one Django thread.
It counts autocommit statements on the loop and checks that active transactions keep their connection.
The PostgreSQL suite needs ICU collations and permission to install extensions, including `pgcrypto`.
It checks that Django compiles selected array, hstore, trigram and aggregate queries on the caller loop.
Run the local differential tests on each supported Django series and on free-threaded Python.

For performance measurements, build release wheels with the same compiler settings.
Compare fresh QuerySets, end-to-end reads and changing query shapes. Trace a separate run to verify which stages execute.
See the [benchmark commands](src/topics/async-orm.md#postgresql-parameters-and-prepared-statements).
