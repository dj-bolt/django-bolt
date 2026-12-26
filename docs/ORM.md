# Maintain the PostgreSQL query builder and compiler

Django owns the public `QuerySet`, database routing, field behavior, transactions and exception types.
Bolt can replace query construction, compilation and row processing for supported reads and writes.
Each stage can defer to Django. The [user guide](src/topics/async-orm.md#build-a-query-on-the-event-loop) lists the supported operations.

## Follow a query

| Stage | Entry point | Responsibility |
| --- | --- | --- |
| Start a QuerySet | `python/django_bolt/_orm_native.py` | Install hooks only for enabled loop reads. Keep public methods and Django's lazy evaluation. |
| Describe a model | `_orm_schema.py`, `_orm_hooks.py`, `src/orm/guard.rs` | Share field metadata and an empty plan. Check live hooks and lookup registrations. |
| Reuse a plan | `_orm_reuse.py`, `src/orm/guard/reuse.rs` | Compare a prebuilt query with the state of its last inspection. |
| Build a plan | `src/orm/plan.rs`, `predicate.rs`, `value.rs` | Resolve columns, copy mutable inputs, preserve null semantics and record the original operations. |
| Resolve relationships | `_orm_relations.py`, `src/orm/joins.rs` | Map relation paths to tables and columns. Preserve alias scope, nullability, join promotion and ordering. |
| Resolve expressions | `_orm_expressions.py`, `_orm_calls.py`, `_orm_summary.py`, `src/orm/expressions.rs`, `expressions/functions.rs`, `annotations.rs`, `annotated_sql.rs`, `summary.rs` | Resolve field references, aliases, output types, groups, aggregate filters and HAVING. |
| Compile a write | `_orm_native_writes.py`, `src/orm/writes.rs` | Reuse the predicate compiler. Keep Django's field preparation, conflict rules, routing and transaction boundaries. |
| Compile a terminal operation | `src/orm/query.rs`, `sql.rs`, `_orm_postgres.py` | Check the actual backend. Return SQL, separate bound values and a description of the result. |
| Validate a Django query | `_orm_eligibility.py`, `_orm_contrib.py` | Check the resolved query, fields, backend and live hooks before it crosses a thread boundary. |
| Compile a Django query | `_orm_resolved.py`, `src/orm/resolved.rs`, `src/orm/resolved/` | Emit PostgreSQL and the column metadata that Django uses to hydrate a result. Preserve aliases and related selections. |
| Invoke application code | `_orm_intercept.py`, `_orm_extensions.py`, `_orm_write_extensions.py` | Check the enclosing statement before calling custom SQL hooks. Run the hooks on the Django worker that owns the compiler. |
| Execute the statement | `async_orm.py`, `_orm_transaction.py` | Use the existing pool or the transaction's connection. Preserve logging, cancellation and cursor ownership. |
| Build results | `_orm_rows.py`, `src/orm/rows.rs` | Use decoded values. Preserve Django's model state, row class, result cache and prefetch behavior. |

A QuerySet branch shares immutable steps with its parent. Its filter values belong to the branch.
When a later hook replaces a query construction method, replay existing steps with
the original Django method on a private query. Restore the live methods before adding
a new step. SQL rendering observes the hooks installed when the query executes.
The process can retain up to 128 model schemas. Eviction leaves existing plans valid.
A separate cache holds up to 128 relation graphs. Each graph can include up to 64 joins.
Check the live field and relation hooks after a cache hit.
Tables in a relation graph share checks for common field classes. A third cache
retains up to 128 sets of Django class dictionaries and expected method identities.
Each execution checks individual fields, lookup registrations, foreign keys and model metadata.

On GIL builds of CPython 3.12–3.14, enabling the native ORM can register one
dictionary watcher for the interpreter. Subscribe to already loaded Django
and psycopg classes at startup, after installing the QuerySet methods.
CPython picks the recipients before each write. Registering in the middle
of an error callback could miss a change.

Rust can reuse successful hook checks on these classes while their
dictionaries remain unchanged. A 1 KiB bit set tracks dictionaries that
have received a write. After a change, inspect that class directly for
the rest of the process. A hash collision only adds a direct check. This
keeps a frequently changed attribute such as `Field.creation_counter`
from invalidating every class on every join. A separate counter detects
edits during the live checks themselves.

Give `constants()` the class, not `vars(cls)`. A guard cannot find the class of a mapping proxy.
It then compares each of those rows on every read.

Always inspect modules, instance dictionaries, late arrivals and mappings
with nonstandard keys. Keep the original checks when no watcher slot is
available or the runtime lacks the API. CPython delivers notifications
before a write, so free-threaded builds always check dictionaries directly.

A plan can have up to 64 operations. A longer chain can continue as a Django query.

### Choose a compiler

`_orm_native.compile_select()` accepts plans built while the event loop was running.
It emits SQL directly from the plan. Inspecting `queryset.query` replays the plan into
a Django `Query`. The same representation can arrive from a manager or a synchronous helper.
`_orm_resolved.compile_statement()` compiles that tree in Rust, including nested queries.
It leaves field conversion, public ORM methods and model construction hooks with Django.

Preserve Django's filter order when allocating aliases. A foreign key that
uses the local ID column can still reserve an alias, even when the JOIN is
absent from the SQL. For a negated reverse lookup, the aliases available in
the current filter determine whether the correlated EXISTS compares a related
row or its parent. A later filter starts a new scope. When replay creates an
EXISTS internally, expose an ordinary Django Query for that operand too.

A child query can start a new plan from a concrete `Query`. This includes
operations such as `acount()` and `afirst()` that Django evaluates on a clone.
`_orm_root.untouched()` verifies the initial SELECT, including inherited defaults,
WHERE state and clone hooks. Resolve field names against Django’s current field
map when adding a filter. Recheck the live query after a pool wait. Keep
`pending()` and Django’s `_clone()` separate from this check so inspecting,
cloning or executing the parent cannot change its representation.

For a filtered, projected, ordered or sliced QuerySet, `_orm_terminal.lower()` reads the
live query. It recognizes comparisons, text patterns, ranges, null tests and
membership tests, joined by AND, OR, XOR and NOT. A comparison can have a date, a time, a decimal or a UUID,
and it can read a part of a date or time. The right side can be an `F()` column or arithmetic.
Django adds `IS NOT NULL` tests for nullable columns below NOT. Bolt removes them, because the plan adds them again.
Below an optional join, it compares the number of tests with the plan.
`_orm_relations.Links` finds the many-to-many field of an automatic table. The subquery of an `exclude()`
becomes a native `EXISTS`. Its aliases start after the tables that Django removed from the path.
`_orm_projection` checks each selected column, alias and iterator. The plan
preserves ordering, limits and repeated predicates. The caller can share and
mutate a lookup between calls. Use a plan again only after `_orm_reuse.read()` compares the complete state.

`_orm_reuse.py` and `src/orm/guard/reuse.rs` keep the plan of a query from its second read.
Rust takes a snapshot of each value that one can reach from the `Query`, except the models behind a field.
Each later read compares the live objects with it. It also checks the guards that the first inspection used,
and the live schema. Any difference causes a full inspection.
A snapshot needs a rule for the class of each value. Without a rule, each read makes the full inspection.
Before you add a class to `_RULES`, find all other state that its inspection reads.
A guard, `_live()` or `_adapters()` must cover that state. The docstring of `_orm_reuse.py` has the list of checks.
A plan does not contain the active time zone. Each read finds it.
A check that accepts more than one state uses `_OrmGuard.holds()`, which records nothing. Each read must repeat this check.
`add_node()` adds a class of `django.contrib.postgres` after the application loaded its module.
A query without a filter and without an annotation can have no entry, even if it has an expression in `ORDER BY`.
The table holds up to 1024 plans. It keeps scalars and classes, but no query, lookup or expression.
Its entry belongs to the last filter and the last annotation of the query, which all clones share.
Rust removes it when one of them is deleted. A query that one request builds leaves no entry.

`lower()` also accepts resolved annotations: columns, literals, arithmetic, `Case`, standard functions and plain aggregates.
A filter, an ordering or `alias()` can use an annotation. A group can have HAVING conditions.
`_orm_expressions.resolved()` reads the live operands and rebuilds the inputs for a new plan.
It checks each column, literal, operator and cached output converter.
`_orm_calls.py` lists the standard functions and checks their classes, their output fields and the type names of `Cast`.
Rust renders two texts for a condition. Django adds parentheses when it resolves an annotation again,
for example in a filter. A condition of an annotation can also change the join of an earlier filter.
An annotation can combine aggregates, or use the alias of an earlier aggregate. A filter on it goes to HAVING.
The group keys of such an expression are its operands without an aggregate. Bolt accepts only plain columns as these keys.
Bolt leaves these shapes to the resolved compiler: other database functions, a function on the right side
of a lookup, and two `filter()` calls on one multi-valued relation.
It also leaves a `Case` if no `When` remains, and a wrapper of a literal.
The parameter of a date function contains the active time zone. Read the zone at each compilation, not when you build the plan.
Django groups by the operand of an `ExpressionWrapper`, unless `values()` names the wrapper.
An `ExpressionWrapper` also gives its output field to the operand. Bolt declines a group if that changes the SQL.
Reject a shape that only a compiler can render before you read its schema.

`_orm_lists.py` describes `StringAgg` and `ArrayAgg`. It uses a contrib class only if the application loaded its module.
The delimiter and the `ORDER BY` are options of the aggregate. `NULLS FIRST` and `NULLS LAST` stay in Django.
`_orm_windows.py` describes `Window()`, and `src/orm/expressions/windows.rs` renders it.
A window has no aggregate, so it does not group its query. A grouped query also groups by the partition and the order of the window.
Bolt leaves these windows to Django: a filter on the window, a window in another expression, and a frame with an exclusion.

`_orm_summary.inputs()` checks the arguments of `aggregate()` before Bolt reads the query.
`src/orm/summary.rs` resolves them against the plan. The statement has one of two layouts:

- Without a group, a slice or distinct rows, each aggregate reads the table.
  `aggregate()` ignores the annotations that it does not use.
- In the other cases, each aggregate reads a subquery. An annotation keeps its alias there.
  Each model column gets the alias `__col1`, `__col2` and so on, as in `Query.get_aggregation()`.

An argument can combine aggregates, or use an earlier argument.
Bolt leaves these arguments to Django: an `F()` in a `filter`, a `Case` that tests an earlier argument,
a custom output field, a `Subquery()` annotation in the first layout, and an alias that an annotation also has. `distinct()` with fields is an error in Django.

`_orm_correlated.Scope` reads the inner `Query` of a subquery with the same checks as the outer one.
It accepts `Exists()`, a `Subquery()` annotation of one column, and the operand of `__in`, `exact`, `gt`, `gte`, `lt` and `lte`.
A query that the handler builds can also have annotations, a group or a set operation in its inner query.
The inner plan replays its steps on a schema with the aliases of Django. See `Query::rescoped()`.
The first read of a prebuilt query with a subquery annotation goes to the resolved compiler, except in a set operation.
There, the live checks of the inner query cost more than the compilation. The next reads can reuse a plan.
It turns each resolved `OuterRef()` into a column of the outer query. The depth has a limit.
Callers can share an operand between clones, so read it again for each execution.
Bolt leaves these inner queries to the resolved compiler: a lock, a path through a multi-valued relation,
and a prebuilt query with a group, an annotation or a set operation.
`none()` is an operand only for `__in`.
Rust renders the inner statement with the alias prefix and the parameter order of Django.
When you call a new Django method on a subquery, add its name to `_METHODS`.

`_orm_ordering` describes an ordering key that is not a name: an expression, its direction and the position of the nulls.
The plan keeps the key of the application and compares the description again for each read.
Bolt leaves an expression that is also a selected column to Django. It also leaves expressions
in the ordering of distinct rows, of an operand and, in most cases, of a group.

`only()` and `defer()` add one `load` step that selects a subset of the columns of the model.
With `select_related()`, `load_related()` also selects a subset of the columns of each related model.
Groups, `distinct()`, `values()`, subqueries and a second `only()` or `defer()` reject that step.
Django combines and validates the names there. It also handles the names of a relation that the query does not select.
`count()` and `exists()` select no column, but Django still validates the names.

`none()` gives no rows with no statement, if its hooks are those of Django.
`_orm_scalar` builds the final query of `count()` and `exists()` for the other shapes.
Django resolves the same constant expression again for each of these calls.

`_orm_combined.lower()` reads `union()`, `intersection()` and `difference()`. It lowers each operand
with the same live checks and joins the plans in one `Combine` step. Operands can be filtered,
projected, ordered, sliced, empty or nested. A query has at most 64 operands and eight levels.
Django adds an ORDER BY column that is not selected to the operands. Such a column makes the row
wider than the model, so the loop removes it before Django builds the row.
Django can write that column to state that other clones share, and a later compile then fails.
Leave those shapes to Django: hidden columns in nested, grouped or distinct operands.
Also leave expression orderings and operands with `select_related()` columns to the resolved compiler.

Public iteration can use the same plan, but the caller keeps the query. `_retain()` leaves the state
that Django's compiler leaves: the base table, the joins of `select_related()` and the lookup properties
of the shared expressions. An ordering by a foreign key can create a new alias even when its final
reference count is zero. Use the resolved compiler for such an ordering.
An evaluated parent still serves its cached rows on iteration. A fresh
`aget()` or `aaggregate()` reads the current predicates on its own plan.

For a concrete join, bind each predicate to its original alias and keep the
joins in the order Django introduced them. Even an unselected inner join can
exclude rows when a foreign key has no database constraint. If a new filter
could reuse a trimmed alias, let Django resolve the join first.

Follow `SQLCompiler.find_ordering_name()` when expanding a related model's
`Meta.ordering`. With `Author.Meta.ordering = ["pk"]`, `order_by("author")`
orders by the joined author's primary key. An explicit `order_by("author__pk")`
can use the local foreign key. Keep those columns separate when determining
which joins, grouping columns and hidden `DISTINCT` columns are required.

Django can share a query between a set operation and its operands. A clone can
share individual lookup objects even after its WHERE tree is copied. Retain
the shared lookup objects when a branch first exposes its query. A local
branch needs only a copy of the WHERE tree. For a set operation keep the
original and public query together and follow the installed Django version
when deciding which operands lose their ordering.

A second `filter()` on a reverse or many-to-many relation adds a join. Django
resolves the names of `order_by()` and `distinct()` at compilation, so they use
the newest join. Move an earlier sort key to that join. A key that names a
selected column keeps the join of the column.

The SQL text of a chained query can differ from Django's in these ways:

- The order of independent joins, and the numbers of their aliases.
- The columns of `GROUP BY` that a selected primary key already determines.
- A second copy of a sort column that `distinct()` adds to `SELECT`. Bolt does not
  return it.
- An inner join in place of an outer join if a database constraint makes both
  return the same rows.

These differences do not change the rows. There is one limit for a key with
`db_constraint=False` that points to a missing row. Bolt can omit that row if a
filter and the `filter` of an aggregate both test the key, and the query then
sorts by the relation.

Build forward and reverse foreign key joins in the order of Django's existing
aliases, with the join type of each alias, then add any paths required by `select_related()`. The selected columns
follow model field order, which can differ from the join order. Check each
alias, parent, field pair and live ON clause. `matches_joins()` verifies that the plan
renders the same joins with the same types. Removing a predicate can leave an inner
join that excludes rows with missing targets. Preserve it through the
resolved compiler. Let Django resolve new paths against previously trimmed
aliases. A scalar operation can discard the related selection while keeping
the joins used for filtering.

Leave router initialization to Django. A router that only implements
`allow_migrate()` does not choose a database for a query. After initialization,
inspect the instance and its classes for read, write and relation hooks.
Repeat this check on each operation. Keep dynamic lookups and custom
descriptors on a worker.

A single-row read with a database router clones the predicates before asking for the
database. Django copies the WHERE node and can share individual lookups with the parent.
Clones also share resolved annotation objects. Keep their mappings separate
and check shared operands before the parent uses its native plan again.
Inspect cached converters without forcing a lazy output field to resolve.
For routed updates, resolve assignments on the private update query before asking for
the rollback and execution aliases. Keep that query if the worker must finish the operation.
An immutable native UPDATE on a known database can bind its operands before
opening the first connection. If a receiver installs a wrapper and the pool
declines the command before sending, pass the same SQL and parameters to the
Django cursor. Rebuilding from the caller's QuerySet could target different rows.
Recheck routing before lowering the target of a bulk update or delete.
A bulk update intersects the existing predicates with each batch's primary keys.
Django's model, lookup, compiler and routing overrides can all affect which rows
qualify. A failed check must leave the original query available for Django.

A local `aupdate()` checks assignment and `F()` targets against the live field
map. Check the field classes Django would infer for expression operands too.
When an assignment needs Django resolution, validate the full backend before
resolving expressions and again before compiling the resulting update.

The resolved compiler checks runs of ordinary scalar fields together in Rust.
Stop at the first field that needs a Python rule and resume on the same iterator.
A field or its cached column can change between queries, so retain only the
class rules across statements.

Use `_orm_subqueries.scalar_operand()` to check QuerySet operands in an INSERT or an ordering expression.
The check accepts a stored query or a validated plan. Only the real expression can materialize the plan.
A successful check in an expression does not authorize the same object as a bound literal.
Detach the query's per-table alias lists before resolving a scalar assignment.
Django can rename an alias even if a different field later prevents the write.

The resolved compiler returns SQL and parameters, or a list of pairs for inserts.
A return value of `None` declines the query before execution. An empty result uses
Django's `EmptyResultSet` rules. An application error must reach the caller once.
Do not catch an adapter exception and attempt the statement again.

Enabling native compilation also intercepts ordinary synchronous ORM calls.
Without an async caller, Rust compiles on the thread that owns the Django connection.
A sync transaction, open cursor or execute wrapper also keeps that connection.
For eligible autocommit statements from a sync helper called via `sync_to_async`,
the worker can pass the finished SQL and bindable parameters to the caller’s loop.
Custom compilers and unsupported hooks keep Django's normal implementation.
A worker hook can include a nested query in a SQL fragment. During that callback,
`_orm_nested.py` routes the nested statement through the same native compiler.
For ordinary PostgreSQL queries, `query.sql_with_params()` and `str(query)` use
the local renderer with the default alias, as Django requires. They do not dispatch
the SQL. A compiler given `django.db.connection` retains the proxy on the current thread.
When a PostgreSQL feature needs the server version, the owning synchronous compiler can
use Django's temporary connection. A preview or an event loop cannot open one. Explicit calls to a Django compiler's `as_sql()` retain their own implementation.

If a hook runs SQL through a Django cursor, execute the outer statement on that connection.
A temporary execute wrapper records cursor use during compilation. It cannot observe direct calls to the underlying driver.
Remove only that wrapper. A connection signal can add another one before compilation returns.

Django hashes selected expressions to find their positions in an ordered result.
A lazy text parameter can run application code during hashing.
Use a new expression tree for each compiler in a differential test.
A shallow query clone shares cached expression identities and can hide the first call.

The Django compiler can reuse a separate cache of SELECT templates. Recheck
the backend, the fields on both sides of each join and any table SQL hooks
before storing or reusing a template. Django reads `join_fields` to build the
ON clause. The column names in `join_cols` can outlive a change to those fields.
PostgreSQL can also prepare a statement on a physical connection.
The native compiler needs neither cache. None of these caches store query results.

## Preserve result and transaction semantics

Resolve the Django connection wrapper for each operation, after routing.
Keep it with the pool for that operation only.
Never store a request's wrapper in the shared pool or the query plan.
A worker that runs a custom decoder needs its own wrapper.

Resolve adapter and field rules before you send SQL. For server-side binding,
copy each adapted parameter into a shared Rust buffer before queueing the
statement. Store offsets until libpq needs pointers. Keep SQL NULL distinct
from a value of length zero and reject embedded NUL bytes in text parameters.

Django can resolve a `FileField` or `ImageField` to a path that it has
already saved. To compile this write on the loop, verify the stored wrapper,
descriptor, field and conversion methods. Recheck them after opening the
connection. An upload, open file or image dimension update can use storage.
Keep that work on the worker. Keep the checks off Django's compiler instance.

For many-to-many changes, verify the generated manager and both through-table
foreign keys before using Django’s target IDs, conflict plan and removal
filters. Keep the read, removal and additions of a set operation in the same
transaction. A late hook can make a later step unsafe. After a write starts,
roll back the operation instead of starting over on a worker.

Use the scoped QuerySet for a related manager's `create()`, `get_or_create()`
and `update_or_create()`. An existing row outside the relation cannot satisfy
the lookup. Django adds a many-to-many link only for a new target. If that
step needs a worker, hand off only the link. Never repeat the insert.

For a reverse foreign key, validate the full batch before assigning the
parent on any child. Bulk removal changes the database only. For a nullable
field, `set()` can compare keys when Django uses standard model equality
and no receiver observes row construction. Keep the read and writes together
in one transaction. With `bulk=False`, save each supplied row in order
when adding it. To remove a link, fetch the row and save only its foreign
key. These saves require a private transaction. Let Django handle custom
save methods, signal receivers and application iterators.

For a cascading delete, use the collector's batches and ordering. A related
model that Django must collect can have dependents eligible for fast deletion.
Read its keys on the same lease as the root, recheck the deletion plan and
pass those rows to Django's CASCADE handler. Prepare all statements before
writing. A listener can connect during a read. Check again before building
any model instances so initialization receivers run once on Django's worker.
If a required delete receiver appears after a DELETE has already started,
raise and roll back the operation without repeating the write.

Apply converters in the final column order.
Django selects the root columns first, then the annotations, then the related columns.
Build the selected objects and set the relation caches before you expose the result.
If a hook changes during I/O, give Django the fetched rows.
A loop transaction cannot transfer its connection to a synchronous hook.
A subquery can lock rows even when the outer statement has no lock.
Propagate the connection state through each nested SELECT. Refuse locks on a borrowed wrapper.
On a Django connection, check autocommit. On a loop lease, the driver has already sent BEGIN.
After a write hook has run, a change that makes the statement unsafe to render
must fail before dispatch. Replaying the write could invoke the hook twice.
A SELECT hook can add an ordering expression. Check new expression classes on the worker before rendering the new clause.
If the hook changes the query in an unsupported way, raise `NotSupportedError` before sending the statement.
If a connection-local adapter produces parameters the driver cannot accept,
raise `NotSupportedError` before moving the prepared write to another connection.

A loop transaction uses a separate PostgreSQL session. Check Django cursors at execution, including cursors opened before the lease.
A matching Django wrapper or database alias cannot establish that two operations use the same session.
Bolt passes its own `_Statement` through Django's cursor wrapper for instrumentation.
Keep this path available while rejecting a second session from the same transaction context.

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

Unknown Django series use Django's compiler. Compare the upstream implementation before enabling a new series in `Features::for_django` and `_orm_resolved.enabled()`.
Keep version differences in that feature map where possible. For example, Django 6.1 changed how negated membership handles a nullable column.

Run the upstream tests with the matching Django installation and a disposable PostgreSQL server.
The harness checks the source archive against `uv.lock` or the pinned release hashes in `scripts/django_orm_parity.py`.
The `--native`, `--transactions`, `--postgres`, `--models`, `--extended`, `--extra` and `--additional` selections also support Django 5.2.20 and 6.0.11.
On Django 5.2.20, `--additional` uses Django's normal discovery for the full `timezones.tests` module.
It finds 67 tests, including 48 database tests also in `--models`.
A class decorator hides the six admin tests from Django 5.2 discovery. Django 6.0 and later expose them.
In both subprocesses, `--additional` sets the process time zone to Django's `TIME_ZONE` as `django.conf.Settings` does.
This keeps `date.today()` and the admin's local date consistent in `ListFiltersTests.test_datefieldlistfilter_with_time_zone_support`.
The `--connections` selection always requires `--owned`.
Install Pillow to include the optional ImageField tests.
Use PostgreSQL 17 for `--postgres` on Django 5.2.20. Two upstream index tests can raise `KeyError: 'type'` on PostgreSQL 18 before Bolt loads.
Review each expected query count when Django changes a test.

```bash
python scripts/django_orm_parity.py --native
python scripts/django_orm_parity.py --native --standalone --compiler --server-binding --writes --require-native
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --models
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --extended --require-native
python scripts/django_orm_parity.py --standalone --compiler --writes --owned --additional --require-native
python scripts/django_orm_parity.py --standalone --compiler --writes --owned --connections --require-native
python scripts/django_orm_parity.py --standalone --compiler --writes --owned --extended --require-native --report /tmp/extended.json
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes --extra
python scripts/django_orm_parity.py --transactions --standalone --server-binding --writes
python scripts/django_orm_parity.py --postgres --standalone --server-binding --writes --require-native
python scripts/django_orm_combinations.py /tmp/orm-client.json --require-native
python scripts/django_orm_combinations.py /tmp/orm-server.json --require-native --server-binding
```

The native suite checks successful compilation, execution and row processing.
Every upstream suite compares individual passing, skipped and expected-failure test IDs.
Use `--require-native` to track the SQL object from a successful Rust compilation.
On the loop, the monitor observes driver submission and completion.
On a Django connection, it checks the SQL at cursor entry, before execute wrappers.
This includes a bound UPDATE redirected to its owning cursor before a loop send.
A raw cursor call with the same SQL object must leave that origin available.
The report separates original completions (`local_completed`) from wrapper rewrites (`local_rewritten_completed`).
Wrappers can forward a statement more than once. The report counts extra completions in `local_repeated_completed` when present.
A rewrite or a blocked call cannot satisfy the native completion check.
The check fails on an unmatched submission, even for an expected database error.
`loop_submitted` counts queue attempts. `loop_stale_retries` counts attempts after a connection closed before a send.
Only the same read operation can resubmit its original SQL after this signal.
It also fails if a wrapper forwards SQL it just compiled with Django.
The monitor detects calls from Bolt to Django's statement compiler, including on a worker or before a send.
This covers nested statements, direct calls to Django for column metadata
and use of Django's predicate compiler with a cached SQL template.
With `--writes`, the monitor also rejects an ORM executor that bypasses Bolt
when compiling or submitting SQL. It counts direct calls to Django's
statement compiler even if no cursor opens. For example, an empty `__in`
lookup can stop at compilation, and a synchronous read on a running loop
must still raise Django's `SynchronousOnlyOperation` before database I/O.
Statement counts exclude fixture SQL, transaction control, raw cursor calls and
explicit inspection such as `str(qs.query)`. The `as_sql_callers` table separately
records every call to Django’s statement `as_sql()` methods by immediate caller.
It includes Django tests that instantiate compilers directly and never submit the SQL.
The `as_sql_sites` list records the test ID, caller, compiler method and number of calls.
The original runner stores the corresponding fixture data in `fixture_as_sql_callers` and `fixture_as_sql_sites`.
Use `--disable-native` with `--require-native` as a negative control.

Run the same selection with `--owned` to keep Django's test classes, fixtures,
transactions and cursor lifetimes intact. It requires `--compiler --writes --require-native`.
It accepts native statements on the owning connection even if no query reaches the loop.
The transaction suite already preserves its fixtures. The `--native` suite specifically
checks construction on the loop. Neither suite accepts `--owned`.
The `--connections` selection uses `--owned` with default client binding. It exercises
Django's server-side cursor lifetimes and serializer constraint checks.
Use `--report PATH` to record the matched test IDs and SQL counts after all gates pass.
The `sql_by_test` mapping counts queue and cursor entries per method. It omits
methods without an ORM submission, including tests that only inspect the SQL.
Many suites overlap. Count distinct test IDs when combining results.

The combinations script compares iteration, count, existence and explicit query
replay in separate stock and Bolt processes. Its strict mode requires the Rust
builder for the first three operations. After reading `qs.query`, iteration can
use the builder again or the Rust renderer for resolved queries. Each operation
must submit and complete exactly one statement on the loop through the same path.
The transaction suite runs setup, each test and cleanup on one Django thread.
It counts autocommit statements on the loop and checks that active transactions keep their connection.
The PostgreSQL suite needs ICU collations and permission to install extensions, including `pgcrypto`.
It checks where selected array, hstore, trigram and aggregate queries compile.
Run the local differential tests on each supported Django series and on free-threaded Python.

### Compare full Django discovery

`scripts/django_orm_suite.py` runs the pinned distribution's `tests/runtests.py`
twice in separate processes using two fresh databases per run. It enables
`django_bolt.orm` and writes only for the second run. Django retains its original
test methods, test classes, fixtures, skips and per-backend expected failures.
The runner also compares skip reasons, expected exception types and subtest counts.
The runner checks the test bodies and separately checks ORM queries made during
setup and teardown. The JSON keys `sql` and `fixture_sql` contain those counts.
Successful fixture statements cannot satisfy the test body check. The observation
window is the parent process's `run_suite()`. It excludes test database creation
and removal, SQL inspection and child processes launched by a test.
Django's regular TestCase transactions keep their own cursors, so this run
measures compilation coverage. Use the loop suites to check scheduling separately.

Use a disposable PostgreSQL server with permission to create databases and install
extensions. Install a matching Django pin, the Bolt wheel, GNU gettext and the
dependencies in Django's `tests/requirements/py3.txt` and `postgres.txt`.
Large schemas may need `max_locks_per_transaction = 512` on PostgreSQL 17.
Set `DJANGO_BOLT_TEST_POSTGRES_DSN` and run the following command.

```bash
python scripts/django_orm_suite.py --report /tmp/django-suite.json
```

For a smaller reproduction, append one or more dotted Django test labels.

## Measure performance

For performance measurements, build release wheels with the same compiler settings.
Compare fresh QuerySets, end-to-end reads and changing query shapes. Trace a separate run to verify which stages execute.
See the [benchmark commands](src/topics/async-orm.md#postgresql-parameters-and-prepared-statements).
