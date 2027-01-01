---
description: Query the Django ORM from async and sync handlers, return QuerySets, avoid N+1 queries, use transactions and tune the ORM thread pools.
---

# Async ORM

Use the Django ORM in Bolt handlers as in Django views. An `async def` handler uses the async ORM API (`aget()`, `acreate()`, `async for`) or returns a lazy QuerySet. A `def` handler uses the sync ORM API, and Bolt runs it on a thread pool.

## Return a QuerySet

A read handler can build a QuerySet and return it. By default, Bolt evaluates it in the ORM thread pool.
If middleware needs a [request lane](middleware.md#keep-thread-local-state-with-the-request), Bolt uses that thread instead.

The examples on this page use these models:

```python title="blog/models.py"
from django.conf import settings
from django.db import models


class Tag(models.Model):
    name = models.CharField(max_length=50, unique=True)


class Article(models.Model):
    title = models.CharField(max_length=200)
    body = models.TextField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="articles")
    published = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    tags = models.ManyToManyField(Tag, blank=True, related_name="articles")


class Comment(models.Model):
    article = models.ForeignKey(Article, on_delete=models.CASCADE, related_name="comments")
    author_name = models.CharField(max_length=100)
    text = models.TextField()
```

```python title="blog/api.py"
import msgspec

from django_bolt import BoltAPI

from blog.models import Article

api = BoltAPI()


class ArticleItem(msgspec.Struct):
    id: int
    title: str
    published: bool


@api.get("/articles")
async def list_articles() -> list[ArticleItem]:
    return Article.objects.filter(published=True).order_by("id")
```

```bash
curl localhost:8000/articles
```

```json
[{"id": 1, "title": "Hello Bolt", "published": true}, {"id": 2, "title": "Async ORM", "published": true}]
```

The return type tells Bolt how to read the rows:

| Return type | How Bolt reads the QuerySet |
| --- | --- |
| `list[SomeStruct]` (a `msgspec.Struct`) | `.values()` of the Struct fields. A nested Struct of a foreign key or a one-to-one relation reads the related row in the same query. |
| `list[SomeSerializer]` (a Bolt `Serializer`) | Model instances, with `select_related()`, `prefetch_related()` and `annotate()` from the fields. See [Serializers](serializers.md#return-a-queryset). |
| no return type | Return a `.values()` QuerySet. A QuerySet of model instances gives a `500` error, because JSON has no encoding for a model. |

A nested Struct reads only a foreign key or a one-to-one relation. A `None` relation gives `null`, so type the field `AuthorOut | None` when the key can be empty.
A reverse one-to-one relation with no row also gives `null`, with a default on the field or without one.
Name the field of a reverse relation as the attribute of the model instance: the `related_name`, not the `related_query_name`.
A hidden relation (`related_name="+"`) has no attribute. The `related_query_name` of a `GenericRelation` gives a manager on the instance, not one object.
Bolt reads these two relations only with `.values()`: from a QuerySet response with no pagination.
A page, a model instance and a list of instances give a `TypeError` that names the field.
For a list of related rows, such as the tags of an article, use a Bolt `Serializer` as the item type. A Struct field for such a relation gives a `TypeError` that names the field.

Bolt also loads the relations of a nested Struct for model instances. This applies to a page of `@paginate`, to a model instance that a handler returns, and to a list of model instances. Each relation costs one query for all the instances. A relation that the QuerySet loads with `select_related()` costs no query.

## Read and write single rows

In an `async def` handler, call the async form of each QuerySet method. It has the prefix `a`:

```python
import msgspec

from django_bolt import BoltAPI
from django_bolt.exceptions import NotFound

from blog.models import Article

api = BoltAPI()


class ArticleIn(msgspec.Struct):
    title: str
    body: str


@api.post("/authors/{author_id}/articles", status_code=201)
async def create_article(author_id: int, data: ArticleIn) -> dict:
    article = await Article.objects.acreate(author_id=author_id, title=data.title, body=data.body)
    return {"id": article.id}


@api.get("/articles/{article_id}")
async def get_article(article_id: int) -> dict:
    try:
        article = await Article.objects.aget(id=article_id)
    except Article.DoesNotExist:
        raise NotFound(detail="Article not found")
    return {"id": article.id, "title": article.title}


@api.delete("/articles/{article_id}")
async def delete_article(article_id: int) -> dict:
    deleted, _ = await Article.objects.filter(id=article_id).adelete()
    return {"deleted": deleted}
```

```bash
curl localhost:8000/articles/99
```

```json
{"detail": "Article not found"}
```

| Sync | Async |
| --- | --- |
| `get()`, `first()`, `last()` | `aget()`, `afirst()`, `alast()` |
| `create()`, `get_or_create()`, `update_or_create()` | `acreate()`, `aget_or_create()`, `aupdate_or_create()` |
| `update()`, `delete()` | `aupdate()`, `adelete()` |
| `count()`, `exists()`, `aggregate()` | `acount()`, `aexists()`, `aaggregate()` |
| `bulk_create()`, `bulk_update()` | `abulk_create()`, `abulk_update()` |
| `instance.save()`, `instance.delete()` | `await instance.asave()`, `await instance.adelete()` |
| `for row in qs` | `async for row in qs` |

A sync ORM call in an `async def` handler raises Django's `SynchronousOnlyOperation`, and the client gets a `500` response. This also applies to a relation that is not loaded, for example `article.author` after `aget()`.

By default, `DJANGO_BOLT_ORM_THREADS` limits concurrent ORM calls in the shared pool.
ORM calls on a request lane use that lane's database connection. They do not count against this limit.
See [Tune the thread pools](#tune-the-thread-pools).
On PostgreSQL you can opt into [async reads](#run-async-reads-on-the-event-loop) and [writes](#writing-on-the-event-loop) on the worker’s event loop.

## Read rows with SQL

Use `await fetch_all(sql, params=None, *, using="default")` for one trusted query that only reads data.
It returns a list of tuples. An empty result gives an empty list.

```python
from django_bolt.db import fetch_all


async def article_titles(author_id: int):
    return await fetch_all(
        "SELECT id, title FROM blog_article WHERE author_id = %s ORDER BY id",
        [author_id],
    )
```

Pass values through `params`. Keep the SQL and the database alias under application control.
Give each column a distinct name if a custom cursor returns mappings.
Use `using` to select the database. Raw SQL has no model for Django's routers.
The database role must enforce read access. Bolt does not validate SQL or prevent writes.

With `BOLT_ASYNC_ORM_ON_LOOP`, eligible PostgreSQL reads use the same connections as async QuerySets.
Other reads use a Django cursor on the thread that `sync_to_async(thread_sensitive=True)` selects.
An error after dispatch propagates to the caller. Bolt does not repeat the query on a thread.
Use a sync function with `transaction.atomic()` for writes, locks or statements that share session state.

## Iterate over a QuerySet

Use `async for`, or an async comprehension:

```python
from django_bolt import BoltAPI

from blog.models import Article

api = BoltAPI()


@api.get("/titles")
async def list_titles() -> list[str]:
    return [article.title async for article in Article.objects.filter(published=True).order_by("id")]
```

```json
["Hello Bolt", "Async ORM"]
```

With the default settings, `async for` loads all rows on an ORM thread or the request lane.
It then iterates over them in memory.

For a result with many rows, use `aiterator()`. It reads `chunk_size` rows at a time, and it does not keep the rows:

```python
from django_bolt import BoltAPI
from django_bolt.responses import EventSourceResponse

from blog.models import Article

api = BoltAPI()


@api.get("/articles/export")
async def export_articles() -> EventSourceResponse:
    async def events():
        async for article in Article.objects.order_by("id").aiterator(chunk_size=500):
            yield {"id": article.id, "title": article.title}

    return EventSourceResponse(events())
```

On PostgreSQL, Django reads the chunks from a cursor of the server. Thus the memory of the process holds one chunk.
A returned QuerySet with a `list[Struct]` return type reads only the Struct fields, with `.values()`, and makes no model instances. Return the QuerySet when the rows need no change.

## Use the ORM in a standard Django project

For an existing Django ASGI application or an asyncio program, install the Django Bolt wheel and register its ORM app in your settings.

```python title="settings.py"
INSTALLED_APPS = [
    # Your existing Django apps
    "django_bolt.orm",
]
```

Keep Django’s `django.db.backends.postgresql` engine, URL configuration and ASGI server. With psycopg 3 and libpq 14 or newer on supported Unix platforms, registration enables eligible async reads. Ordinary Django views keep their usual signatures.

```python
from django.http import JsonResponse

from shop.models import Product


async def inventory(request):
    rows = Product.objects.filter(quantity__gt=0).values("id", "quantity")
    return JsonResponse({"products": [row async for row in rows]})
```

The app registers the same ORM implementation used by Bolt workers. It needs no `BoltAPI`, server command, middleware or replacement database backend. Set `BOLT_ASYNC_ORM_ON_LOOP = False` to disable it explicitly. Writes remain on Django’s usual path until you enable [loop writes](#writing-on-the-event-loop). Other backends keep Django’s original execution path.

A standard loop has its own pools per alias. Django opens the physical connections on a thread. A single native I/O thread per process drives PostgreSQL sockets for standard loops and posts completions to the owning loop. Direct async reads can compile and build rows on that loop. An application SQL hook or converter that needs a Django connection runs on its owning thread. The native thread starts on first use. A Bolt worker uses its existing runtime.

Use a long-lived ASGI loop to reuse connections. `asyncio.run()` shuts down its pools automatically. If your application manages the event loop manually, call `async_orm.close_loop_connections()` from that loop after requests finish and before closing it. A connection created by synchronous middleware can carry transaction state or tenant settings that are absent from a separate connection. Keep loop reads disabled when you rely on that state. Explicit thread-sensitive contexts outside Django ASGI requests and calls originating from `async_to_sync()` retain thread affinity.

For a fair comparison on the same asyncio loop, run the two commands below with a disposable PostgreSQL database configured as described under [prepared statements](#postgresql-parameters-and-prepared-statements).

```shell
python python/benchmark/async_orm.py --standalone --django --extended --iterations 16
python python/benchmark/async_orm.py --standalone --extended --iterations 16
```

### ORM calls inside synchronous helpers

When you enable loop reads, Bolt intercepts Django’s PostgreSQL compilers across the process. A thread-sensitive `sync_to_async` call can issue several ORM queries. You do not need to register the helper, manager or QuerySet subclass with Bolt.

```python
from asgiref.sync import sync_to_async
from django.db.models import Count


@sync_to_async
def article_summary():
    articles = Article.objects.filter(published=True)
    counts = articles.values("author_id").annotate(total=Count("pk"))
    return articles.count(), list(counts)
```

Call `await article_summary()` from an async view. The helper runs once on a sync thread. For each eligible query, the calling event loop compiles the query in Rust, sends the SQL and receives the rows. The sync thread waits, then Django processes the rows. A custom lookup or field can require synchronous code during compilation. Bolt can run the custom hook on the helper’s thread and compile the surrounding statement in Rust. If the hook needs a custom compiler, Django compiles the query on that thread. Eligible statements can still run on the loop.

If you pass a standard Django method directly, Bolt can avoid the sync thread altogether. For example, `await sync_to_async(Article.objects.get)(pk=1)` can use the same path as `await Article.objects.aget(pk=1)`. This also applies to standard QuerySet methods, generated managers and calls such as `await sync_to_async(list)(articles)`.
For an index or a slice, you can pass `operator.getitem` and the QuerySet to `sync_to_async`.
The standard manager can have helper methods if they preserve the behavior of Django's methods. If the QuerySet has already loaded its rows and completed all prefetches, evaluation can use those same objects. A custom method, signal or lazy argument can require a sync thread. Writes require [the separate write setting](#writing-on-the-event-loop).

A cloned QuerySet can reuse annotations after Django caches their built-in value converters.
Bolt also recognizes ordinary database-generated columns and expression checks such as `Q.check()`.
Bolt can compile window frame exclusions and related ordering such as `F("author__name").asc(nulls_last=True)` on the loop.
For queries that use `django.contrib.postgres`, Bolt can compile standard array, range and hstore lookups on the loop.
This also applies to trigram similarity, `JSONBAgg` and statistical aggregates such as `Corr`.
Django still converts the rows on the helper's thread.
Application converters and custom output fields can still require a worker.

A sync transaction or execute wrapper can span several calls on one Django thread. In a standalone app, Bolt keeps subsequent reads on that thread until the block ends. Django records queries that a sync helper captures on the connection of that helper.

The compiler hook only handles buffered ORM statements. Raw cursors, explicit `thread_sensitive=False` calls, synchronous transactions, locking reads, custom execute wrappers and server-side cursors retain Django’s connection. A helper that needs one database session for multiple operations should run inside Django’s `transaction.atomic()` on the sync thread. If a query needs a synchronous connection inside `async_orm.atomic()`, Bolt raises to protect the transaction.

## Run async reads on the event loop

Django's async ORM runs each call on a thread, and Bolt loads a QuerySet that a handler returns on a thread. On PostgreSQL, Bolt can run these reads on the event loop, with no thread:

- a QuerySet that a handler returns,
- `async for` over a QuerySet,
- `aiterator()`,
- `aget()`, `afirst()`, `alast()`, `aearliest()` and `alatest()`,
- `aexists()` and `acontains()`, even with `prefetch_related()`,
- `ain_bulk()` for model instances, including batches and composite primary keys, and for standard projections on Django 6.1 or newer,
- `acount()` and `aaggregate()`,
- `aexplain()`, `arefresh_from_db()` and `aprefetch_related_objects()` with standard models and relations,
- the count of the rows and the rows of a page for `@paginate`,
- `await request.auser()`, when the auth backend loads the user by primary key.

With the Bolt server, add the setting in your project.

```python title="blog/settings.py"
BOLT_ASYNC_ORM_ON_LOOP = True
```

Keep your existing handlers. Bolt reads the setting when the server starts.

1. Bolt can build a query in Rust or compile an existing Django query in Rust. Django handles unsupported queries.
   When you inspect a supported query with `query.sql_with_params()` or `str(query)`, Bolt renders the SQL locally using Django's default alias.
2. Bolt sends the statement on a connection of the event loop. The loop serves other requests while PostgreSQL works.
   On a Bolt worker, Rust puts each result on the ready queue of the loop that sent the query.
   The waiting task resumes in its own Python context.
   Bolt selects this path when it opens the connection.
   It uses Python callbacks for standard asyncio loops and custom schedulers.
   It also uses callbacks if debug mode is on when the worker opens the connection.
3. Bolt builds plain model instances, projections and supported objects from `select_related()`.
   Django handles custom conversions, model hooks and other related objects.

The result follows Django’s sync ORM. The setting defaults to off unless you install the standalone ORM app.

Eligible direct reads avoid the switch to a worker thread.
Measure the effect on your deployment with the [HTTP benchmark](#postgresql-parameters-and-prepared-statements).

An earlier benchmark used six routes, one process, a local PostgreSQL server and 64 connections.
The table shows the change in throughput when the benchmark enabled loop reads.

| The server process runs on | A returned QuerySet | The async ORM calls |
| --- | --- | --- |
| One core | 4 to 11% more requests in one second | 6 to 57% more |
| Two cores | 82 to 119% more | 97 to 155% more |

Use psycopg 3 with libpq 14 or later.
Bolt supports Django's PostgreSQL engine (`django.db.backends.postgresql`) and PostGIS engine (`django.contrib.gis.db.backends.postgis`).
Django registers the spatial types on each PostGIS connection that Bolt opens.
On PostGIS, Bolt can compile eligible nonspatial reads in Rust.
Django still compiles spatial queries and writes on this backend.
The setting has no effect on Windows.

The first PostGIS distance calculation can read the units of the spatial reference system from the database.
If a field converter needs this read, Bolt uses a thread.
Django caches the units, so later reads can use the event loop.

For each worker thread and database, the `django_bolt.async_orm` logger tells where the reads run, at the `INFO` level.

### Build a query on the event loop

Start with an ordinary manager inside your async view. Use the same QuerySet methods as in Django.
For example, filter published articles before you select a page.

```python title="blog/api.py"
from django.db.models import Q

from blog.models import Article


async def article_page(term: str, offset: int) -> list[dict]:
    articles = Article.objects.filter(published=True)
    matches = articles.filter(Q(title__icontains=term) | Q(body__icontains=term))
    page = matches.order_by("pk").values("id", "title")[offset : offset + 20]
    return [row async for row in page]
```

On Django 5.2, 6.0 and 6.1, Bolt can build this query in Rust before Django creates a SQL query.
Each new QuerySet keeps its own plan. You can apply different slices to the same filters.
Bolt shares column metadata for up to 128 model schemas per process.
Two separate caches hold up to 128 sets of relation paths and 128 sets of field class checks.
Bolt checks each field instance on every use. On CPython 3.12–3.14 with the GIL,
it can use class dictionary notifications to detect changes to Django's methods.
If notifications are unavailable, Bolt checks the methods directly.
Each execution binds the current parameters and runs the query in PostgreSQL.

| Operation | What the native compiler supports |
| --- | --- |
| Filter rows | Local fields, foreign keys, nested `Q` conditions with AND, OR, XOR and NOT, and `exclude()` |
| Join tables | Forward and reverse relationships, many-to-many paths, related ordering and nested `select_related()` |
| Combine results | `union()`, `intersection()`, `difference()` and compatible QuerySet combinations |
| Use another query | Subqueries, correlated `Exists()` expressions, membership filters and comparisons with `Subquery()`. The other query can have annotations or groups |
| Calculate values | `F()` references, literal `Value()` expressions, arithmetic, date arithmetic, `ExpressionWrapper()`, `Case()`, `alias()` and `annotate()` |
| Call text functions | `Lower`, `Upper`, `Length`, `Trim`, `LTrim`, `RTrim`, `Concat`, `Replace`, `Substr`, `Left`, `Right`, `LPad`, `RPad`, `Repeat`, `Reverse`, `StrIndex`, `Chr` and `Ord` |
| Call date functions | `Now`, `Trunc`, `Extract` and their variants for each unit, such as `TruncMonth` and `ExtractYear` |
| Call number functions | `Abs`, `Ceil`, `Floor`, `Round`, `Mod`, `Power`, `Sign`, `Sqrt`, `Exp` and `Ln` |
| Call other functions | `Cast`, `Coalesce`, `NullIf`, `Greatest` and `Least` |
| Group rows | `values().annotate()` with supported aggregates, filtered aggregates, expressions over aggregates and filters on grouped values |
| Rank rows | `Window()` annotations with the ranking functions, `Lag`, `Lead`, `FirstValue`, `LastValue`, `NthValue` or an aggregate, and an optional frame |
| Compare values | Equality, inequalities, `in`, `range`, `isnull`, common text lookups, `regex`, and the parts of a date or time such as `__date` and `__year` |
| Order rows | Names, `"?"`, and functions, arithmetic or `F()` with `asc()`, `desc()`, `nulls_first` and `nulls_last` |
| Load some columns | `only()` and `defer()`, also with `select_related()` or `annotate()` |
| Select rows | Model instances, `values()`, ordinary, flat or named `values_list()`, `distinct()`, ordering, `reverse()` and slices without a step |
| Read results | Async iteration, `aiterator()`, single-row reads, `ain_bulk()`, counts, membership and existence checks |
| Summarize rows | `Avg`, `Count`, `Max`, `Min`, `StdDev`, `Sum`, `Variance`, `StringAgg` and `ArrayAgg` over columns, arithmetic and annotations, with `filter`, `distinct` or a literal `default`. The QuerySet can have groups, joins, a slice or `distinct()` without fields |

For dates and times, the builder accepts plain dates, datetimes with a standard time zone, times without a time zone, and durations.
With `USE_TZ = False`, it also accepts naive datetimes. A lookup such as `__date` uses the current time zone of the read.

Bolt can populate the relation caches of the selected models, including the reverse cache of a one-to-one relation.
A missing optional relation gives `None`.
For a relation filter, Bolt can use a key from a model instance if you already loaded the key.
Django handles deferred keys and checks for unsaved objects.

You can use `Case()` and these functions in filters, ordering, group keys and aggregates.
For example, `annotate(name_key=Lower("name")).values("name_key").annotate(total=Count("id"))` groups rows by name.
You can also group rows by month with `annotate(month=TruncMonth("created")).values("month").annotate(total=Count("id"))`.
A date function uses the time zone that is active when the query runs.
Django handles a subclass and a custom output field.
It also handles a filter on `ExtractYear()`, and a date lookup such as `month__year=2024` on an annotation.

You can project a Boolean comparison with `annotate(above_target=GreaterThan(F("score"), F("target")))`.
Use Django's comparison lookups on integer columns and numeric values.
You can also use a `Q` object, as in `annotate(active=Q(score__gt=0))`, or give a lookup to `filter()`.
Django handles grouped comparisons and filters on the Boolean alias.

For an ordinary `JSONField`, Bolt applies Django's converter in the order of the selected columns.
Rust can render PostgreSQL key and index transforms and comparisons with JSON null. Django runs custom decoders on their owning thread.
A model can also have a custom scalar field such as a `TextField` subclass.
If the field only changes how Django converts its values, Bolt can still compile counts and explicit projections of the other columns.
For a standard column projection, Bolt can still render the SQL while Django calls the custom converter on the owning thread.
The file and image descriptors still create file objects on first access.
Bolt can also build instances of models that inherit fields from abstract models, including Django's default `User`.
Django handles inherited hooks such as a custom `from_db()`.
For named tuples, Bolt uses Django's row class for the entire result, including streamed results.

### Compile an existing Django query

When you inspect `queryset.query` or add an operation outside the native builder,
Bolt replays the earlier operations into a Django query. You can keep extending it.
For example, a filter on a window annotation can use Django’s expression resolution and still
use Rust to generate SQL for the window, its ordering and the filter on its result.
The same compiler handles eligible queries built before entering the loop.

A shared QuerySet can still use the native builder. When it represents the
model’s initial SELECT, Bolt checks the original query each time you filter,
project, order or call a method such as `acount()` or `afirst()`. The new
operation leaves the parent and its result cache alone.

If you created a QuerySet before entering the loop, Bolt can read its
current filters, ordering, limits, `distinct()` fields and `select_related()`
paths directly. This works for single-row reads such as `aget()` and `afirst()`, as well as `acount()`, `aexists()` and
supported aggregates. You can also select local columns with `values()` or
`values_list()`. Bolt can keep the plan of a query that you read again.
Before each read, it compares the complete query with that plan. Thus, changes to the query and
its parameters are visible on the next call. Django’s result cache rules still apply.

The query can also contain subqueries. Bolt supports a QuerySet in an `__in`
filter, `Exists()` with `OuterRef()`, and `Subquery()` in `annotate()`. You can
filter and order by such an annotation. Bolt reads the inner QuerySet again on each call.

You can also iterate over a filtered QuerySet or one of its slices. For
example, a filter on `author__name` can reuse an existing inner join whether
or not you select the author with `select_related("author")`. Bolt reads the
current filter values and checks the joining fields before each execution.
You can also build a `union()`, `intersection()` or `difference()` in a helper and
read it later. Bolt reads the current state of each operand on every execution.
An evaluated QuerySet returns its cached rows on a second iteration. Use
`.all()` to get a new QuerySet when you want fresh results.

With writes enabled, Bolt follows Django’s routing order for updates, bulk updates and deletes.
An update preserves its target if opening a new connection runs a receiver that changes
the original QuerySet. More complex queries can use the resolved compiler.

A cascading delete can also stay on the loop. For example, deleting an
author can collect the author's posts and delete their comments on one
PostgreSQL connection. Bolt uses Django's collector to order the deletes.
Deeper cascades, custom deletion handlers and signal receivers can require
Django's worker thread.

You can use ordinary `TextChoices` and `IntegerChoices` members in filters.
Bolt keeps the parameter type so psycopg can select the same adapter.
A lazy translation can run application code when Django converts it to text.
Bolt keeps that conversion on the Django thread.

The setting also applies to ordinary synchronous ORM calls. In a synchronous view
with no calling event loop, Rust compiles on the current thread and Django executes
the query on that thread’s connection. A transaction, an open cursor or an execute
wrapper can also require the original connection. The cursor and its results stay
there. Django still owns routing, model hooks and transaction boundaries.

If a SQL hook uses a Django cursor during compilation, Bolt keeps the outer query on that connection.
This preserves changes the hook makes to the PostgreSQL session.
Use a Django cursor in the hook. Bolt cannot observe direct calls to the underlying driver.
A hook can change the query during compilation.
If a change makes compilation unsafe, Bolt raises `NotSupportedError` instead of running the hook again.

A custom compiler, a replaced Django method or a query that Bolt cannot safely
render can still use Django's SQL compiler. Bolt decides before sending the SQL.
For supported queries, `str(queryset.query)` and `queryset.query.sql_with_params()` use Rust.
Calling a Django compiler's `as_sql()` method directly keeps Django’s implementation.

To compare the two compilers, keep loop reads on and disable native compilation.

```python title="blog/settings.py"
BOLT_ASYNC_ORM_NATIVE = False
```

### Reuse SQL that Django compiles

Each worker keeps up to 128 SELECT templates per database alias in its regular connection pool.
The explicit transaction pool has a separate limit of 128.
A template contains SQL around the `WHERE` clause and column metadata.
Django compiles the filter with fresh values on each call.
A compilation template saves work while generating SQL in Python.
PostgreSQL's prepared statements are separate. They let one connection reuse
a statement after receiving the same SQL and parameter types several times.
Changing the number of values in an `IN` list can require new SQL on the server
even when Bolt reuses its compilation template. Neither cache stores rows.

Both Rust compilation paths work without a template hit.
When a QuerySet already contains a Django query, Rust checks its live fields and expressions
and rebuilds the SQL and column metadata. A warm template can be faster for repeated queries of this kind.

For example, `Article.objects.filter(pk__in=ids).aexists()` can reuse a template when the length of `ids` changes.
Each execution sends the correct number of parameters.
A different projection, join, order or slice can require a different template.
For annotations and aggregate summaries, the filter SQL must also match.
Bolt skips templates longer than 4096 characters.

Bolt can reuse templates for standard joins, `select_related()`, many-to-many filters and common annotations.
Django compiles more complex queries in full.
Each fresh QuerySet reads the current rows. An evaluated QuerySet retains Django's usual result cache.
Each model instance has independent state.

`ain_bulk()` respects Django's batch size and key width. You can use a composite primary key, a loaded unique field, a single-column unique constraint or a matching `distinct(field)`. On Django 6.1 and later, standard `values()` and `values_list()` projections can run on the loop too.

### Prefetching relations

Bolt can run the primary query and the related queries on the event loop for standard foreign keys, one-to-one relations and many-to-many relations in either direction. Multiple lookups share the parts of a path they have in common. For example, with a foreign key from each post to its author, this reads the authors, their posts and the tags in three queries when all three levels have rows.

```python
authors = Author.objects.prefetch_related("posts__tags", "posts__author")
async for author in authors:
    for post in author.posts.all():
        print(post.author, list(post.tags.all()))
```

Django populates the relation caches. Each post reuses its author object. You can also use `Prefetch` with a filtered or sliced QuerySet and `to_attr`. The related query follows Django's database routing, including an explicit `using()` on the inner QuerySet.

For a `GenericForeignKey`, Bolt groups targets by content type and loads each group separately. It also supports reverse generic relations and `GenericPrefetch` with ordinary QuerySets. Cold content type lookups run on the loop when possible. Creating a missing content type requires Django's synchronous manager.

With `aiterator()`, prefetching runs per nonempty chunk. Inside an atomic ORM block, each related query uses the cursor’s connection between fetches. Outside a block, a cursor holds a slot on its connection. If no slot is available for a related read, Bolt runs that read on the ORM thread pool so the cursor can make progress. Custom descriptors, custom managers and deferred fields used to match rows can also require the thread pool.

### PostgreSQL parameters and prepared statements

Bolt checks the loaders on the active cursor before it decodes rows in Rust.
These include the stock psycopg loaders for booleans, integers, OIDs, floats and `bytea`.
On a UTF-8 connection, Bolt also recognizes the standard text loader for character types, `name`, `inet`, `cidr` and `jsonb`.
Django installs the text loader for the network types and `jsonb`.
If every column uses a supported loader, Rust decodes the entire result.
For mixed results, Bolt can split the work between Rust and psycopg in batches of eight or more rows.
Rust must support at least four columns and more than half of all columns.
If a loader constructor can change the loaders for later columns, psycopg decodes the full batch.
It also decodes the full batch when the result does not meet these limits.
If the client encoding or the text loaders change, Bolt uses fresh psycopg loaders on that connection.
Each statement in a pipeline keeps the loaders that were active when Bolt sent it.
Custom loaders and time zone conversions run in the task that requested the rows.
Bolt applies Django's field converters before building model instances.

By default, Django's cursor formats parameters on the client. To send the parameters separately and allow PostgreSQL to reuse statements, set Django's existing database options. These options also affect synchronous queries on the same alias.

```python title="blog/settings.py"
BOLT_ASYNC_ORM_ON_LOOP = True
DATABASES["default"].setdefault("OPTIONS", {}).update(
    server_side_binding=True,
    prepare_threshold=5,
)
```

With this example, the sixth execution of the same SQL and parameter types on one connection can prepare the statement. Each execution sends fresh values and reads fresh rows. This server cache is independent of the SQL compilation cache. Set `prepare_threshold=None` (Django's default) to use server-side binding without named statements. Leave preparation disabled with a pooler that switches PostgreSQL sessions between transactions.

For UTF-8 SQL with positional `%s` markers and a tuple of values, Rust handles the markers and escaped `%%` signs.
Each set of parameters uses a fresh psycopg transformer and the cursor's current adapters.
With client-side binding, psycopg quotes each value.
With server-side binding, Rust numbers the markers. The psycopg transformer supplies the values, types and wire formats for each execution.
The loop pool can reuse up to 128 server layouts for SQL up to 4096 characters.
A layout contains only the SQL and the requested marker formats.
Named parameters, explicit formats and other unsupported layouts use psycopg's query parser.

For plain ASCII SQL without percent signs or parameters, Bolt can send the SQL directly.
The connection still honors its preparation threshold. Bolt checks the cursor's conversion methods
before each send, so a replacement installed on a warm connection still runs.

Each loop connection tracks up to 100 candidate statements and 100 prepared statements, or fewer if psycopg's `prepared_max` is lower. Bolt prepares only SQL starting with `SELECT ` up to 4096 bytes and 128 parameters. Other queries can still use bound parameters. Bolt evicts the least recently used entry when the cache fills and retires the connection after a prepared statement fails. It propagates the error without retrying the failed query.

Measure your workload before enabling preparation. With a built wheel installed, set `DJANGO_BOLT_TEST_POSTGRES_DSN` to a test PostgreSQL server where the user can create databases. From the repository root, compare the same operations in each mode.

```shell
python python/benchmark/async_orm.py --django
python python/benchmark/async_orm.py
python python/benchmark/async_orm.py --server-binding
python python/benchmark/async_orm.py --server-binding --prepare-threshold 5
```

Use `--django` to turn the setting off on the same worker. This skips the two raw SQL calls specific to Bolt's driver. Add `--scalars` to compare counts, existence checks and membership tests, including a changing `IN` list, a sliced count and a join. Use `--prefetch` to run six relation workloads, including nested lookups and a slice per parent. Use `--iterations 48` to run 48 operations per batch (the default is 150). The script reports median microseconds per operation after warmup. Add `--concurrency 16` to each command to measure operations per second across 16 tasks in one worker. Use `--churn --iterations 384` to compare eight frequent `IN` list sizes, 192 changing sizes and an even mix of the two. Add `--full-compiler` to `--churn` to compile each SELECT from scratch on the same loop driver. Separately, compare `--server-binding` with and without `--prepare-threshold 5` to measure preparation on the server. These measurements exclude HTTP and database setup.

Use `--combined` to measure model construction, joins, annotations and bulk projections. Use `--writes` to benchmark one-row updates and eight-row inserts. Use `--mutations` for `asave()` inserts and updates, `acreate()` and eight-row `abulk_update()` calls. Use `--lifecycle` for conditional creates and updates, deletes, split batches and locked changes. Use `--extended --iterations 16` to compare bulk conflicts, mixed keys, direct cascades, eight single-row batches and transactional iteration. The iterator benchmark reads the first row, the first chunk and all 4,096 rows separately. Try `--stream-chunk 2000` to compare Django’s default chunk size with the benchmark’s 128 rows. Use `--db-delay-ms 2` with a local TCP connection to simulate extra round-trip time. Add `--django` to a write benchmark to use Django’s normal async ORM. Each run creates and drops a separate test database.

Use `--construction` to measure the cost of building QuerySets without a database.
Use `--builder` to time fresh queries with changing values on PostgreSQL.
The benchmark checks the results of point reads, projections, joins, related models, annotations and grouped counts.
Run `--trace-builder` separately to count native statements, Django compiler calls and thread changes.
Use `--trace-loop` to count coroutine starts and suspensions in `async_orm.py` for the same reads.
Each entry in `starts` counts a new coroutine once. The `yields` field counts suspensions in each stack frame.
One database wait can suspend several nested coroutines.
The trace also counts futures, tasks and callbacks created on the caller loop.
`delivery_handles` counts handles that post a result from the database reactor to the worker.
The `handles` field includes the callback that resumes the waiting task.
Warmup and tracing run separately from throughput measurements.
Use `--trace-writes` to check inserts, updates, bulk operations and deletes.
Add `--no-native` to repeat a trace with Django's compiler and the same loop driver.

```shell
python python/benchmark/async_orm.py --standalone --construction --iterations 2000
python python/benchmark/async_orm.py --standalone --builder --concurrency 8 --no-native
python python/benchmark/async_orm.py --standalone --builder --concurrency 8
python python/benchmark/async_orm.py --standalone --trace-builder
```

Use `--interception` to compare direct async methods, `sync_to_async` calls and a sync helper that issues two reads. Run `--trace-dispatch` separately to count thread changes and compiler calls after warmup.

```shell
python python/benchmark/async_orm.py --standalone --interception --concurrency 8
python python/benchmark/async_orm.py --standalone --django --interception --concurrency 8
python python/benchmark/async_orm.py --standalone --interception --concurrency 8 --full-compiler
python python/benchmark/async_orm.py --standalone --trace-dispatch
python python/benchmark/async_orm.py --standalone --trace-dispatch --full-compiler
```

The trace counts calls to asgiref in each direction.
It shows where Bolt and Django compile queries and where they execute statements.
`resolved_loop` and `resolved_thread` count statements that Rust compiled from existing Django queries.
The `connection_loop` and `connection_thread` counters record Django's wrapper lookups. A lookup can reuse an open connection.

A hit in the compilation cache can skip `as_sql()` and still compile a new filter. For the interception benchmark and trace, `--full-compiler` disables the native builder and sets the SELECT cache capacity to zero. This leaves the PostgreSQL binding and preparation settings unchanged.

Run the upstream tests from the Django source distribution that the lockfile specifies. The harness compares the selected tests against Django on PostgreSQL and records which cases exercised the loop driver. It needs a test role with permission to create databases.

```shell
python scripts/django_orm_parity.py --native
python scripts/django_orm_parity.py --native --standalone --compiler --server-binding --writes --require-native
python scripts/django_orm_parity.py --extended --standalone --compiler --server-binding --writes --require-native
python scripts/django_orm_parity.py --additional --standalone --compiler --server-binding --writes --require-native
python scripts/django_orm_parity.py --connections --owned --standalone --compiler --writes --require-native
python scripts/django_orm_parity.py --extended --standalone --compiler --writes --owned --require-native --report /tmp/extended.json
python scripts/django_orm_parity.py --models --standalone --compiler --server-binding --writes
python scripts/django_orm_parity.py --extended
python scripts/django_orm_parity.py --extended --server-binding --writes
python scripts/django_orm_parity.py --extra
python scripts/django_orm_parity.py --extra --server-binding --writes
python scripts/django_orm_parity.py --standalone --server-binding --writes
python scripts/django_orm_parity.py --standalone --compiler --server-binding --writes
```

With `--native`, the harness checks that selected Django tests use the native compiler and the PostgreSQL driver.
It checks the original Django assertions after it loads the rows.
Add `--writes` to verify the SQL that the driver executes for each write.
Add `--compiler` to test direct `sync_to_async(list)` calls.
Use `--models` to compare additional Django model, form, authentication and database routing tests.
Use `--additional` to cover admin filters, content types, authentication, serializers, formsets and flatpage templates.

Add `--require-native` to check the SQL for each statement Bolt submits during a test.
The harness matches the SQL object returned by Rust to the one sent to PostgreSQL.
It reports queries built directly in Rust, queries compiled from Django trees and
statements involving worker hooks. It also rejects calls from Bolt to Django’s statement
compiler, even when a query raises before execution. With `--writes`, it rejects
ORM calls that bypass interception, including an executor that uses Django’s
statement compiler and returns an empty result without opening a cursor.
The check excludes fixture setup, raw SQL, transaction control and explicit
inspection of a QuerySet’s SQL.

Use `--owned` with `--compiler --writes --require-native` to keep Django's original
test classes and fixtures. This checks compilation on connections held by the tests,
including queries inside transactions. Use `--report PATH` to save the matched
test IDs and statement counts as JSON. Use `--connections` with `--owned` and
the default client binding to check server-side cursors and serializer constraints.

To compare Django’s complete PostgreSQL discovery, install its test dependencies
and run `python scripts/django_orm_suite.py --report /tmp/django-suite.json`.
This runner also checks and reports ORM statements issued during fixture setup
and teardown separately from the statements in the test methods.
See the [full suite instructions](https://github.com/dj-bolt/django-bolt/blob/master/docs/ORM.md#compare-full-django-discovery)
for database and dependency requirements.

Use `--transactions` to run Django's transaction and commit hook tests.
Use `--postgres` to run Django's PostgreSQL suite, SHA functions and generated column tests.
The PostgreSQL suite needs ICU collations and permission to install extensions.
Both commands check which thread compiles the SQL.

```shell
python scripts/django_orm_parity.py --transactions --standalone --server-binding --writes
python scripts/django_orm_parity.py --postgres --standalone --server-binding --writes
```

For the other selections, `--compiler` runs selected synchronous test bodies through `sync_to_async` without translating individual QuerySet calls to async methods. It compares the results with Django and counts statements on the loop. It also counts `as_sql()` calls on and off the loop. A subquery can call `as_sql()` again within one statement.

For end-to-end HTTP timings, use a local PostgreSQL DSN with `host=127.0.0.1`. The following commands start a single-worker server and report request rates, latency percentiles and Linux process memory at 64, 128 and 256 concurrent clients. The last command emulates an extra two milliseconds of database round-trip time with a loopback proxy.

```shell
python python/benchmark/async_orm_http.py --django
python python/benchmark/async_orm_http.py --no-native
python python/benchmark/async_orm_http.py
python python/benchmark/async_orm_http.py --db-delay-ms 2
```

The benchmark uses Bolt's default access log. Uvicorn runs with its access log off.
Use `--no-access-log` on Bolt to compare both servers without a log line per successful response.
The output field `access_log` shows which trials include these lines.
Use `--server-binding` to measure bound parameters without prepared statements.
Add `--prepare-threshold 5` to allow preparation after five executions on the same connection.
The output records both options for each trial.

By default, each request starts from a model manager. Use `--prebuilt` to start from
an unevaluated QuerySet created before the worker loop starts. Each request still
uses fresh parameters and fetches its own results. In the mixed workload the
starting QuerySets have no filters. Use `--workload ranked` to start with an ID
cutoff and descending rank. The client checks that each request returns the
highest-ranked item at or below the cutoff for the requested group. Add `--no-native`
to compare with Django compilation and the same loop driver.

```shell
python python/benchmark/async_orm_http.py --workload mixed --concurrency 32 --no-access-log --prebuilt
python python/benchmark/async_orm_http.py --workload mixed --concurrency 32 --no-access-log --prebuilt --no-native
python python/benchmark/async_orm_http.py --workload ranked --concurrency 32 --no-access-log --prebuilt
```

Use `--prebuilt-filters` to construct a filtered QuerySet per key at startup.
It implies `--prebuilt`. Each request still fetches fresh rows. The `joined`
workload fetches an item and its group. The other four workloads use the
first five of eight item batches. `ranked` fetches the highest rank, `sliced`
reads three rows in descending ID order after skipping the first, `grouped`
returns the count and maximum rank, and `annotated` returns an ID and score.
The client verifies every response against the seeded data.

```shell
python python/benchmark/async_orm_http.py --workload joined --prebuilt-filters --concurrency 32 --no-access-log
python python/benchmark/async_orm_http.py --workload joined --prebuilt-filters --concurrency 32 --no-access-log --django
```

On Linux, compare one Bolt process with two. Keep the total limit at four database connections.
Use `--workers` to set the number of Actix threads per process. Both options default to one.

```shell
DJANGO_BOLT_LOOP_CONNECTIONS=4 python python/benchmark/async_orm_http.py --workload mixed --concurrency 32
DJANGO_BOLT_LOOP_CONNECTIONS=2 python python/benchmark/async_orm_http.py --workload mixed --concurrency 32 --processes 2
```

The client checks that every process answers before it opens the persistent connections for a trial.
`worker_connections` gives the number of those connections per process.
`worker_cpu_seconds` gives the CPU time for each process in the same order.
`server_cpu_seconds` sums these times. The RSS totals count shared pages in each process.
The CPU and RSS measurements exclude the supervisor and PostgreSQL.
When Linux exposes `smaps_rollup`, `total_pss_after_mib` reports the proportional set size of the workers and their supervisor after the run.
This measure divides shared pages among the processes that use them.

For a standard Django ASGI application, install Uvicorn and `psycopg_pool` in the benchmark environment.
Use one Uvicorn worker and Django's standard PostgreSQL backend for each run.
Keep the client count, database settings and test data the same across runs.

```shell
export DJANGO_BOLT_LOOP_CONNECTIONS=4
python python/benchmark/async_orm_http.py --asgi --django --workload reads --concurrency 8 32
python python/benchmark/async_orm_http.py --asgi --django --django-pool 4 --workload reads --concurrency 8 32
python python/benchmark/async_orm_http.py --asgi --no-native --workload reads --concurrency 8 32
python python/benchmark/async_orm_http.py --asgi --workload reads --concurrency 8 32
```

The first two workers do not import Bolt.
The second worker uses Django's connection pool with four connections.
The third worker uses the Django compiler with the loop driver.
The last worker adds only `django_bolt.orm` to the apps of the first worker.
The read workload cycles through four point reads, two joins, one annotation and one grouped count.
For write workloads, the script also enables loop writes in both app runs.

Replace `--workload reads` with `--workload mixed` to exercise changing keys across five operations.
Each client cycles through three point reads, two joins, one annotation, one grouped count and one counter increment.
Clients start at different points in the key rotation so short runs cover more of the 128 groups.
The script checks every response and the committed counters, including warmup requests.
To measure one operation, use `--workload joined`, `annotated`, `grouped` or `increment`.

Remove `--workload` and its value before you use a write option.
Use `--create` to measure one `acreate()` per HTTP POST.
The benchmark checks each response and counts committed rows, including warmup requests.
Use `--locked-update` to lock a row, increment a counter and save it.
The script verifies all 128 final counters after the run.
With `--django`, one synchronous function runs the transaction through `sync_to_async()`.
Check the process exit status before you use the timings.

For a remote test server, set `DJANGO_BOLT_BENCH_REMOTE_DSN` to a dedicated PostgreSQL test connection with a single TCP host and permission to create databases. Use `--remote-db` in place of the local latency proxy. The script creates a random database on that server, migrates it and drops it after the run. The HTTP clients and worker still run locally.

### Writing on the event loop

Enable ORM writes separately in Django settings.
If you already registered `"django_bolt.orm"`, you only need to set `BOLT_ASYNC_ORM_WRITES_ON_LOOP` to `True`.

```python
BOLT_ASYNC_ORM_ON_LOOP = True
BOLT_ASYNC_ORM_WRITES_ON_LOOP = True
```

The following calls can run on an eligible PostgreSQL connection with autocommit enabled.
Rust can compile a local INSERT, UPDATE or DELETE after Django checks the fields and the write options.
This includes batched inserts, conflict updates, arithmetic with `F()` and updates with a separate value for each row.
For queries that need Django’s expression resolution, Rust can also compile the resulting query tree.
You can also use a scalar QuerySet as an insert value.
Select one column and limit the query to one row, for example `prices.values("amount")[:1]`.
PostgreSQL evaluates that subquery as part of the insert.
PostgreSQL can return standard fields with a `db_default` for single-row and bulk inserts.
A batch can mix database defaults and explicit overrides. With `ignore_conflicts=True`,
Django leaves database-generated values unset on the input objects.
Django 6.0 and later also refresh fields assigned an expression in a single-row insert.
Django 5.2 keeps the expression on the model until you reload the field.
Standard `JSONField` inserts support nested data, SQL nulls and `dict` or `list` defaults.
Custom encoders and decoders stay on the Django worker. A write that requires a worker
raises `NotSupportedError` inside `async_orm.atomic()` before sending the statement.
Django keeps control of signals, field hooks, transaction boundaries and cursor ownership.
Set `BOLT_ASYNC_ORM_NATIVE = False` to use Django's compiler for reads and writes.

| Call | Supported operations |
| --- | --- |
| `acreate()`, `instance.asave()` | Standard, fully loaded single-table models with an automatic integer primary key and ordinary fields. PostgreSQL returns the generated key. Saves support `update_fields` and boolean `force_insert` or `force_update`. |
| `aupdate()` | A single-table UPDATE. The return value is PostgreSQL’s affected-row count. |
| `abulk_create()` | One or more batches with standard fields and an automatic integer primary key. A batch may mix explicit and generated keys. Django validates `ignore_conflicts` and `update_conflicts` with their field lists. Ignored conflicts leave generated keys unset. |
| `abulk_update()` | One or more batches with loaded keys and fields. Bolt can compile SQL CASE expressions for ordinary integer keys, literals and supported `F()` expressions. Django resolves other expressions and composite keys. Rust can compile the resulting update. |
| `aget_or_create()`, `aupdate_or_create()` | Ordinary single-table models with automatic integer keys, direct field lookups and simple defaults. New rows receive the same `db_default` values as `acreate()`. Updates lock the matching row. A concurrent unique-key conflict rolls back the insert before another lookup. |
| `QuerySet.adelete()`, `instance.adelete()` | Django fast deletes and cascades with up to one level of collected children. Further dependents must qualify for Django’s fast delete. The result includes counts per model. |
| Related `acreate()`, `aget_or_create()`, `aupdate_or_create()` | Django's reverse foreign-key and many-to-many managers scope the lookup to the parent. A many-to-many manager links new rows only. |
| Many-to-many `aadd()`, `aremove()`, `aclear()`, `aset()` | Django generates the join table. Bolt can change links in either direction in one transaction. A custom through model, routing hook or `m2m_changed` receiver can require a worker. |
| Reverse foreign-key `aadd()`, `aset()`, `aremove()`, `aclear()` | Use saved objects on the same database. Only nullable fields support removal and clearing. Outside an atomic block, Bolt can also save ordinary rows individually with `bulk=False`. |

In autocommit mode, Django can save a new object before it adds a many-to-many link.
If the link fails, check the saved object before you retry.
A prefetched relation, custom save method or signal receiver can require a worker.
Inside `async_orm.atomic()`, use `bulk=True` for reverse foreign-key changes.

For an existing file, Bolt can compile the stored path on the loop.
Django handles uploads and image dimension updates on a worker.
A change to the file or its descriptor during connection setup can also require a worker.

Django initializes each database router. If a router only implements `allow_migrate()`, eligible reads and writes can then stay on the loop.
Bolt checks for `db_for_read()`, `db_for_write()` and `allow_relation()` on each operation.
Django handles routers with dynamic attribute access on a worker.

Bolt can prepare multiple bulk statements together when preparation is independent of earlier results. When a hook or returned key depends on an earlier batch, Bolt keeps Django's preparation order. After PostgreSQL confirms the transaction, Bolt sends the statements in order on that connection. Up to 16 statements can be in flight at once, bounded by `DJANGO_BOLT_LOOP_PIPELINE_DEPTH`. A depth of one disables this batching. Query logging and tracing also use sequential execution. An error in a later batch rolls back the earlier writes. Use a database uniqueness constraint on the lookup fields of `aget_or_create()` and `aupdate_or_create()` to prevent concurrent requests from creating duplicates.

Bulk inserts follow the installed Django version when a database trigger suppresses a row. Django 5.2 processes returned keys inside the transaction. Django 6.x can commit a single group of inserts before checking the returned keys. If this check fails, verify the saved rows before retrying.

With a supplied primary key and no force flags or `update_fields`, Django’s normal save behavior can issue an INSERT after an UPDATE confirms that it matched zero rows. Bolt follows the same rule. It never retries a sent statement after an error. A lost connection or cancellation can leave a write’s outcome unknown. Check the database before retrying.

Models can inherit ordinary fields from abstract base classes for saves and conditional creates. QuerySets and managers can add helper methods while retaining Django’s implementations. This includes `QuerySet.as_manager()` and `Manager.from_queryset()` for compatible reads, prefetching, writes and transaction methods. A custom implementation of a Django operation can require a synchronous connection. Supported default factories include `timezone.now`, `date.today`, `datetime.now` and `uuid.uuid4`.

Outside an atomic ORM block, Django runs custom save hooks, signals, complex cascades and arbitrary callable defaults on its sync thread. With loop writes enabled, the compiler hook can still send eligible autocommit INSERT, UPDATE and DELETE statements to the loop. Synchronous transactions stay on their original connection.

If a write hook changes the query into a form Bolt cannot safely compile,
the operation fails before sending that statement. When an adapter installed on
one connection prepares a write that the loop cannot accept, Bolt raises
`NotSupportedError`. Retrying on a different connection could apply a second
conversion or silently change the values.

Connect signal receivers during application startup. If a new receiver would
need to handle a cascade or many-to-many removal after a DELETE has started,
Bolt raises `NotSupportedError` and rolls back that operation. It never repeats
the write on another connection.

### Atomic ORM blocks

A subquery with `select_for_update()` uses the transaction and connection of the outer statement.
This also applies when the subquery supplies a value or a filter for a write.
PostgreSQL keeps the locks until the transaction ends or you roll back the relevant savepoint.

With both settings enabled, use `async_orm.atomic()` to run supported async ORM calls on one PostgreSQL transaction connection. The following example locks the article until the change commits. A second request that tries to lock the same article waits for the first one.

```python
from django_bolt import async_orm

from blog.models import Article


async def publish(article_id):
    async with async_orm.atomic(using="default"):
        article = await Article.objects.select_for_update().aget(pk=article_id)
        if article.published:
            return False
        article.published = True
        await article.asave(update_fields=["published"])
    return True
```

An exception escaping the block rolls back the transaction. A nested `async_orm.atomic()` on the same alias uses a savepoint. Catch database errors outside the inner block so that it can roll back before you issue another query. If a statement error is caught inside the outermost block without a savepoint, further statements and commit raise `TransactionManagementError`. Rolling back the database leaves Python objects and previously evaluated QuerySets unchanged. Read them again before reusing their values.

- Keep all queries in the task that opened the block. Child tasks cannot borrow its connection. Route every query to the same database, using `.using(alias)` when needed.
- Evaluate lazy QuerySets before leaving the block. Inside the block, `aiterator()` fetches a chunk at a time through a server cursor on the leased connection. Small chunks reduce memory and the wait for the first row. Larger chunks reduce round trips for full scans. With `DISABLE_SERVER_SIDE_CURSORS`, the driver buffers the complete result. For early exit, use `contextlib.aclosing()` to release the cursor promptly. Ending the transaction closes remaining cursors. Rolling back a savepoint invalidates the cursors opened inside it.
- You can evaluate a combined QuerySet from `union()`, `intersection()` or `difference()` on the transaction connection. A method that needs a synchronous ORM thread, for example to run a custom JSON encoder, raises `NotSupportedError` inside this block.
- Bolt blocks SQL through other Django cursors in the same transaction context. This includes held cursors and calls through `asyncio.to_thread()`.
- Keep Django’s standard cursor methods for atomic ORM blocks. A replacement for `_execute_with_wrappers()` or `callproc()` prevents Bolt from protecting the lease.
- Independent drivers and executors that do not copy the context cannot join the transaction. Avoid them inside the block.
- Use [Django’s synchronous transactions](#use-a-transaction) for Django’s own `transaction.on_commit()`, synchronous signals or other operations requiring a Django-managed transaction.
- Both block types use the [transaction pool](#explicit-transactions). A savepoint uses the same connection as its parent block.

### After a successful commit

Register callbacks using the transaction object or the async helper for the current database. Both APIs work in `async_orm.atomic()` and `async_orm.transaction()`.

```python
from functools import partial

from django_bolt import async_orm

from blog.models import Article


async def publish_and_notify(article_id, notify):
    async with async_orm.atomic() as tx:
        changed = await Article.objects.filter(pk=article_id, published=False).aupdate(published=True)
        if changed:
            tx.on_commit(partial(notify, article_id))
```

The equivalent registration without a reference to `tx` is `await async_orm.on_commit(partial(notify, article_id), using="default")`. Outside a Bolt transaction this helper runs the callback immediately. It does not register with Django’s synchronous transaction manager.

Callbacks take no arguments and run in order after the outer commit succeeds and the connection returns to the pool. Bolt runs synchronous callbacks on the ORM executor and awaits async callbacks on the worker. A rollback discards registrations in the rolled-back scope. A callback exception propagates and stops later callbacks unless you pass `robust=True`, which logs ordinary exceptions and continues. The database changes have already committed at that point.

### Explicit transactions

With `BOLT_ASYNC_ORM_ON_LOOP` enabled, `async_orm.transaction()` leases a dedicated PostgreSQL connection. This explicit API can issue writes independently of the setting for automatic ORM writes.

```python
from django_bolt import async_orm

from blog.models import Article


async def publish(article_id):
    articles = Article.objects.using("default")
    async with async_orm.transaction(using="default") as tx:
        article = await tx.get(articles.select_for_update(), pk=article_id)
        changed = await tx.update(articles.filter(pk=article.pk), published=True)
        titles = await tx.all(articles.filter(pk=article.pk).values_list("title", flat=True))
    return changed, titles
```

Only calls on `tx` use the leased connection. **Ordinary Django ORM calls inside the block use independent connections and do not roll back with it.** Use Django’s `transaction.atomic()` in a synchronous function called with `sync_to_async()` for operations that need Django’s own transaction management.

`tx.all(queryset)` returns a fresh list. `tx.get(queryset, **filters)` raises the model’s usual lookup exceptions. `tx.update(queryset, **changes)` returns the affected-row count. The QuerySet must route to the leased database. Use `.using(alias)` to select it explicitly. Custom QuerySet classes, combined queries, prefetches and multi-table updates are unsupported. The transaction raises an error instead of silently moving operations to another connection.

You can also use parameterized SQL with `await tx.execute(sql, params)` and `await tx.fetch(sql, params)`. Use one statement per call and pass values separately. `execute()` returns the affected-row count when available, or -1. `fetch()` returns tuples. The task that opens the block owns it. Nesting `transaction()` blocks or sharing a transaction across tasks raises `TransactionManagementError`. Use `async with tx.savepoint():` for a rollback boundary within the block. A failed statement prevents commit even if you catch its exception. Cancellation closes the connection. If the server already received COMMIT, first check whether it succeeded.

Each event loop has a separate transaction pool per alias, opened on demand and capped at `DJANGO_BOLT_LOOP_CONNECTIONS`. Each active transaction occupies one entire connection. Budget for this pool in addition to the regular read and write pool. A worker using both pools can open up to twice that setting per alias.

### Reads that stay on the ORM thread pool

Some reads need the database connection of a thread, or sync code. For these reads, Bolt uses the ORM thread pool, as with the setting off:

| Read | Cause |
| --- | --- |
| A QuerySet with custom `_prefetch_related_objects()` | Custom prefetch code can query synchronously. Existence checks, counts and aggregates skip the prefetch. |
| `ain_bulk()` with a deferred key, relation key, custom projection or one-shot iterator of IDs | Django handles key conversion and custom iteration on a thread. |
| A read on a route with custom sync Django middleware | The thread of the request keeps state, for example the schema of a tenant. Built-in Django middleware (including `SessionMiddleware`, `AuthenticationMiddleware` and `MessageMiddleware`), async-only Django middleware, and `DebugToolbarMiddleware` keep reads on the event loop. |
| A read in a synchronous Django transaction | Only the connection of the transaction has its rows. A `TestClient` in a Django `TestCase` gives such a connection to the handlers. |
| A read in async code that sync code calls with `async_to_sync()` | The thread of the sync code can have a transaction. |
| A database with another `ENGINE`, for example django-tenants | Another backend can change how a connection opens. |
| A database with `OPTIONS["cursor_factory"]` or with `AUTOCOMMIT` off | Bolt requires standard cursors and a database configured for autocommit. |
| A custom psycopg `row_factory` or a receiver that changes how a cursor executes SQL or retrieves results | Django runs these hooks on the cursor that owns the result and its column metadata. |
| Server-side binding with Django query logging or the Debug Toolbar SQL panel active | Django uses a synchronous cursor to format bound values for the log. |
| A database whose connections have an execute wrapper from a `connection_created` receiver | A wrapper of `connection.execute_wrapper()` is sync code around the query. It measures the time of the query and gets its error. |
| A QuerySet class with its own `get()`, `first()`, `last()`, `earliest()`, `latest()`, `exists()`, `contains()`, `in_bulk()`, `count()`, `aggregate()` or `_fetch_all()`, or with its own iterable class | Your code runs in place of Django's code, and it can query. |
| A model whose rows need a query, for example in `from_db()` or in a `post_init` receiver | Sync code cannot query on the event loop. Bolt finds this at the first read of the model. That read runs two times. |
| A returned QuerySet with the return type `list[SomeSerializer]`, when the Serializer reads model instances | On the ORM pool, a relation that the QuerySet did not load can still load. A plain Serializer reads `.values()` rows, and its QuerySet loads on the event loop. |
| A QuerySet that a sync handler returns with the return type `list[SomeSerializer]`, when the Serializer has validators | A validator is your code, and it can query. With an async handler, validators run on the event loop, also with the setting off. |
| `await request.auser()` with a `get_user` or a `get_user_sync` of your own, or with a user model whose default manager has its own `get_queryset()` | Bolt runs your code, or the manager, for each load. |
| The rows of a page of `@paginate` whose item type is a Struct with a nested Struct | Bolt loads the relations of the rows with sync code. The count of the rows runs on the event loop. |
| A read whose database router queries in `db_for_read()` | Sync code cannot query on the event loop. |
| Writes with the write setting off or outside the [supported cases](#writing-on-the-event-loop) | Django handles these operations on a thread. |

### Connections of the event loop

Django opens each loop connection, with the parameters of `DATABASES`. No thread has a loop connection. Each worker thread has its own loop connections for each database.

- A loop connection has the role of `OPTIONS["assume_role"]`, the time zone and the type adapters of each Django connection.
- Each `connection_created` receiver gets a loop connection when it opens. A session setting of a receiver is thus on it.
- A loop connection is not in Django's connection pool (`OPTIONS["pool"]`), and `CONN_MAX_AGE` does not apply to it.
- Repeated short reads can share a [pipeline](#statements-in-flight-on-one-connection) even when idle connections exist. They can also share a connection that the loop is opening.
- Other reads take the most recently idle connection. If none is idle, the loop opens a connection up to the limit. At the limit, a read can use a free place in a pipeline.
- `aiterator()` opens a cursor of the server, as Django does, and each chunk is one `FETCH` statement on the connection of the cursor. The cursor keeps one place on that connection. Other reads use the other places.
- The cursor closes after the last row. It also closes when the code that reads it stops, for example when the client of a stream goes away.
- With `DISABLE_SERVER_SIDE_CURSORS` in the database settings, `aiterator()` reads all rows with one statement, as Django does.

| Variable | Default | Effect |
| --- | --- | --- |
| `DJANGO_BOLT_LOOP_CONNECTIONS` | `10` | Maximum connections per event loop, database alias and pool. Each alias has a separate pool for transactions. |
| `DJANGO_BOLT_LOOP_PIPELINE_DEPTH` | `16` | Statements that one connection can have in flight. With `1`, a connection runs one statement at a time. |

- A read that waits 30 seconds for a place on a connection fails with Django's `OperationalError`. An idle connection closes after 10 minutes, and a connection older than 30 minutes closes before its next use.

- A read does not use a connection that the database closed while the connection was idle, for example after a database restart. The loop opens a new one.
- A connection that ends during a query fails each read that has a statement in flight on it. Bolt does not send these statements again, because the database can have run them.
- When a request stops during a query, Bolt asks the server to cancel the query. The request does not block the event loop. With more statements in flight on the connection, Bolt sends no request, and the query runs to its end. The server cancels the statement that it runs when the request comes, and that can be the statement of another read. A cancel request that does not end in 30 seconds closes its connection.
- With a database router, one read uses one database: the database that the router gives for the first call.
- With `DEBUG = True`, `connection.queries` and the `django.db.backends` logger have each read, with its time.
- A database error is a `django.db` error around the psycopg error, with the fields that the sync ORM gives.
- A tool that replaces `CursorWrapper.execute` gets the statement of each read. It gets no query time and no database error, because the query runs after that method returns.
- With the Django integration of [Sentry](https://docs.sentry.io/platforms/python/integrations/django/), each read has its query span, with the time and the error of the query. Start Sentry before the server starts.
- [Django Debug Toolbar](debug-toolbar.md) shows each read, with its time and stack trace, while reads still run on the event loop as in production.
- A tool that patches psycopg does not get the reads of the event loop, because psycopg does not send them.

Add the loop connections to the connection count of your database. See [Tune the thread pools](#tune-the-thread-pools).

### Statements in flight on one connection

Bolt uses the pipeline mode of libpq. It can send another statement before the server returns the previous result.
The server runs statements in order on each connection. Each autocommit statement has its own synchronization point.
An error in one statement leaves the next statement independent.
A leased transaction has an exclusive connection. Only a single bulk operation can pipeline its own precompiled statements on that lease.

Bolt measures the time from sending a statement on an idle connection to receiving its result.
After two results within 1 ms each, a repeated `SELECT` can share a pipeline with other short reads.
This keeps connections available for slower work. Each pool keeps timing hints for up to 128 SQL fingerprints.
These hints contain no SQL text, parameter values or rows. PostgreSQL still executes each query.

A slow statement can delay later statements in the same pipeline.
Bolt stops adding work to a stalled connection. It also removes the preference for a query that slows down, fails or gets cancelled.
Changing a parameter can make a query slower before Bolt detects the change.

`DJANGO_BOLT_LOOP_PIPELINE_DEPTH` limits the number of statements in flight on one connection.
At the connection limit, Bolt can also use the eligible connection with the fewest statements in flight.
When every pipeline is full or busy with slow work, the read waits. The oldest waiter gets the next free place.

With libpq 17 or later, Bolt can send several ready statements in one socket write.
On a standard asyncio loop, replies that arrive together can wake the loop once.

An earlier benchmark used one process on one core, 64 clients and 2 ms of database latency.
The table gives requests per second for a handler that returns a QuerySet.

| `DJANGO_BOLT_LOOP_CONNECTIONS` | `DJANGO_BOLT_LOOP_PIPELINE_DEPTH=1` | `DJANGO_BOLT_LOOP_PIPELINE_DEPTH=16` |
| --- | --- | --- |
| `1` | 327 | 3,171 |
| `4` | 1,155 | 3,510 |
| `10` | 2,621 | 3,305 |
| `16` | 3,075 | 3,324 |
| `64` | 3,180 | 3,232 |

With a depth of `16`, the server used one full core at each limit: the round trip to the database did not set the throughput.
With a local database and a limit of `10`, a depth of `16` gave 8 to 24% more requests in one second than a depth of `1`.

A string with two statements is an error in the pipeline mode. The reads of the ORM have one statement.
A connection pooler between Bolt and the database must support the pipeline mode of libpq.

### Measure the pool on one worker

Set `BOLT_ORM_POOL_STATS = True` before you start the server. The default is off.
Call `pool_stats(using="default")` inside the async handler. Pass a database alias to select another pool.

```python
from django_bolt.async_orm import pool_stats


async def read_pool():
    return pool_stats()
```

The function returns a new dictionary. It returns `None` outside a worker loop, before the first pool exists or when counters are off.
A sample never opens a connection.

- `connections`, `idle`, `in_flight` and `waiting` give the current counts of open connections, idle connections, occupied slots and pending waiters.
- `immediate`, `pipelined` and `queued` count how each acquisition starts. The first includes attempts to open a connection.
- `wait_seconds` sums the time until each queued task resumes, including timeouts and cancellations.
- `timeouts` and `cancelled` count expired waits and cancellations during a wait.

Counters start at zero with each pool. They include pool preparation. A pipelined query can still wait for PostgreSQL after acquisition.
Compare snapshots from the same worker. Record query duration separately.

### Set the number of loop connections

The server runs one statement at a time on each connection.
The connection limit sets the maximum number of statements that one pool can run in parallel.
A burst of short reads can use fewer connections than the limit.
Long queries can benefit from more connections because PostgreSQL can run them in parallel.
Measure both throughput and latency with the mix of queries from your application.

```bash
DJANGO_BOLT_LOOP_CONNECTIONS=16 python manage.py runbolt --processes 4
```

Set `DJANGO_BOLT_LOOP_PIPELINE_DEPTH=1` when each read must have a connection of its own. A read at the limit then waits for a free connection.

## Reuse a primary-key read

For a frequent read of the same columns, create one reader at module level.

```python
from django_bolt.queries import primary_key_reader

read_author = primary_key_reader(Author, "name", "email")

@api.get("/authors/{author_id}")
async def author(author_id: int):
    row = await read_author(author_id)
    return {"name": row[0]} if row is not None else None
```

The reader returns a tuple in field order, or `None` for a missing row.
It raises the model's `MultipleObjectsReturned` if more than one row has that key.
It binds the key and reads the database each time. It never caches results.
Pass `using="reports"` to select a fixed database. The default is `"default"`.

With loop reads, the reader can reuse the SQL that Django compiles.
This needs the standard manager, an automatic integer or UUID key and simple local columns.
Other reads use Django's `values_list().aget()`, including joins and custom field converters.

Use a regular QuerySet if access depends on filters, a database router or a schema that changes per request.
The reader does not add authorization checks.

## Avoid N+1 queries

A loop that reads a relation of each row sends one query for each row. Load the relations with the first query:

- `select_related("author")` for a `ForeignKey` or a `OneToOneField`. Django adds a SQL join.
- `prefetch_related("tags")` for a `ManyToManyField` or a reverse relation. Django sends one more query for all rows.

```python
from django_bolt import BoltAPI

from blog.models import Article

api = BoltAPI()


@api.get("/articles/{article_id}/card")
async def article_card(article_id: int) -> dict:
    article = await Article.objects.select_related("author").prefetch_related("tags").aget(id=article_id)
    return {
        "title": article.title,
        "author": article.author.username,
        "tags": [tag.name for tag in article.tags.all()],
    }
```

```json
{"title": "Hello Bolt", "author": "alice", "tags": ["django", "rust"]}
```

Without `select_related("author")`, the read of `article.author` raises `SynchronousOnlyOperation`. An async handler cannot load a relation lazily. Thus a missing load gives an error, not a slow page.

A Bolt `Serializer` as the item type of a `list[...]` return type adds these loads for you. See [Serializers](serializers.md#return-a-queryset).

## Write a sync handler

A `def` handler can use the sync ORM API. Bolt reads the source of the handler at startup. A handler that calls the ORM or a blocking function runs on the default thread pool, not on the event loop:

```python
import threading

from django_bolt import BoltAPI

from blog.models import Article

api = BoltAPI()


@api.get("/articles/{article_id}/sync")
def get_article_sync(article_id: int) -> dict:
    article = Article.objects.select_related("author").get(id=article_id)
    return {"title": article.title, "author": article.author.username, "thread": threading.current_thread().name}
```

```json
{"title": "Hello Bolt", "author": "alice", "thread": "bolt_default_0"}
```

A sync handler that only returns a lazy QuerySet does not run a query itself. Bolt evaluates the QuerySet on the ORM thread pool, as for an async handler.

The detection reads only the source of the handler. It does not see a query in a helper function. Such a handler runs on the worker thread that accepted the request. The query works, but the worker serves no other request until the handler returns. Call the ORM in the handler itself, or use an `async def` handler.

A sync handler on a route with Django middleware always runs off the event loop, on the thread of its request. See [Middleware](middleware.md).

## Use a transaction

On an eligible PostgreSQL worker you can use [Bolt’s atomic ORM blocks](#atomic-orm-blocks). For Django’s own `transaction.atomic()`, put the transaction in synchronous code.

In a sync handler, use `transaction.atomic()` as in a Django view:

```python
import msgspec
from django.db import transaction

from django_bolt import BoltAPI

from blog.models import Article, Comment

api = BoltAPI()


class CommentIn(msgspec.Struct):
    author_name: str
    text: str


@api.post("/articles/{article_id}/comments", status_code=201)
def add_comment(article_id: int, data: CommentIn) -> dict:
    with transaction.atomic():
        article = Article.objects.select_for_update().get(id=article_id)
        Comment.objects.create(article=article, author_name=data.author_name, text=data.text)
        return {"comments": article.comments.count()}
```

```json
{"comments": 3}
```

In an async handler, put the transaction in a sync function and call it with `sync_to_async()` from asgiref:

```python
import msgspec
from asgiref.sync import sync_to_async
from django.db import transaction

from django_bolt import BoltAPI

from blog.models import Article, Comment

api = BoltAPI()


class CommentIn(msgspec.Struct):
    author_name: str
    text: str


def add_comment_and_count(article_id: int, data: CommentIn) -> int:
    with transaction.atomic():
        article = Article.objects.select_for_update().get(id=article_id)
        Comment.objects.create(article=article, author_name=data.author_name, text=data.text)
        return article.comments.count()


@api.post("/articles/{article_id}/comments", status_code=201)
async def add_comment(article_id: int, data: CommentIn) -> dict:
    count = await sync_to_async(add_comment_and_count)(article_id, data)
    return {"comments": count}
```

All queries of the transaction run in the function, on one thread and one connection.

Bolt does not wrap a handler in a transaction. The `ATOMIC_REQUESTS` database setting has no effect on Bolt routes.

## Read the current user

`request.user` loads the user with a sync query on the first read. In an `async def` handler, this read blocks the event loop for the time of the query. Use one of the non-blocking forms:

```python
from django_bolt import BoltAPI, CurrentUser, Request
from django_bolt.auth import IsAuthenticated, JWTAuthentication

api = BoltAPI()


@api.get("/me", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
async def me(request: Request) -> dict:
    user = await request.auser()
    return {"username": user.username}


@api.get("/me/short", auth=[JWTAuthentication()], guards=[IsAuthenticated()])
async def me_short(user: CurrentUser) -> dict:
    return {"username": user.username}
```

```json
{"username": "alice"}
```

- `await request.auser()` loads the user on the ORM thread pool. A later read of `request.user` gets the same object with no query.
- `CurrentUser` is a dependency that gives the user, or a `401` response when there is none. `OptionalCurrentUser` gives `None` in that case.
- In a `def` handler, read `request.user`. The handler already runs off the event loop.

Bolt does not load the user before the handler. A handler that does not read the user sends no user query. With `DEBUG = True` or `runbolt --dev`, Bolt logs each line where a sync read of `request.user` blocks the event loop for 50 ms or more.

See [Authentication](authentication.md) for the auth backends.

## Tune the thread pools

Bolt has two bounded thread pools in each process. Set their sizes with environment variables:

| Variable | Default | Runs |
| --- | --- | --- |
| `DJANGO_BOLT_ORM_THREADS` | `1` when each database is SQLite, else `4` | Returned QuerySets, pagination queries, Django's async ORM calls, `await request.auser()` |
| `DJANGO_BOLT_EXECUTOR_THREADS` | `min(32, CPU count + 4)` | Sync handlers that block, and `django_bolt.concurrency.sync_to_thread()` |

Each value must be an integer of 1 or more. `runbolt` checks both variables at startup and stops with `ImproperlyConfigured` for a bad value.

```bash
DJANGO_BOLT_ORM_THREADS=8 python manage.py runbolt --processes 4
```

If middleware needs a [request lane](middleware.md#keep-thread-local-state-with-the-request), ORM calls run on the thread for that request.

Each thread that runs a query keeps its own database connection. These are the threads of the two pools, the worker threads, and one thread for each running request with Django middleware. Add up the threads of all processes. Keep the total below the connection limit of your database.
With `BOLT_ASYNC_ORM_ON_LOOP`, each worker thread also has up to `DJANGO_BOLT_LOOP_CONNECTIONS` connections (10 by default) to each PostgreSQL database.

SQLite gets one ORM thread by default, because SQLite has one writer and a file lock. PostgreSQL and MySQL can serve parallel queries, so they get four.

To run your own blocking call from an async handler, use `sync_to_thread()`:

```python
from django_bolt import BoltAPI
from django_bolt.concurrency import sync_to_thread

api = BoltAPI()


def render_report(year: int) -> dict:
    return {"year": year, "rows": 0}


@api.get("/reports/{year}")
async def report(year: int) -> dict:
    return await sync_to_thread(render_report, year)
```

```json
{"year": 2026, "rows": 0}
```

`sync_to_thread()` uses the default pool. Do not make another thread pool for ORM work.

## Manage database connections

Bolt does not close database connections at the end of a request. Each thread keeps its connection for the next request.

- With `CONN_MAX_AGE` or `CONN_HEALTH_CHECKS` set, Bolt runs Django's age and health checks before each call on a pool thread.
- After an error, Bolt closes each connection of that thread that Django reports as unusable. A dead connection thus fails one request, not each later request.
- With Django's connection pool (`OPTIONS["pool"]` on PostgreSQL), a thread gives its connection back to the pool when it has no more work. Install `django-bolt[pool]` for `psycopg_pool` 3.3 or later. Bolt then drains the pool when it finds a dead connection.

## See also

- [Serializers](serializers.md)
- [Pagination](pagination.md)
- [Authentication](authentication.md)
- [Middleware](middleware.md)
- [Settings reference](../ref/settings.md)
- [Django: Asynchronous support](https://docs.djangoproject.com/en/stable/topics/async/)
