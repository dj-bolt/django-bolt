"""
Pytest configuration for Django-Bolt tests.

Configures Django once for the test process. Each test process gets a new
SQLite database in a temporary directory, removed at the end of each session,
so no schema from an earlier run survives.
"""

import logging
import os
import shutil
import sys
import sysconfig
import tempfile

import pytest
from hypothesis import settings as hypothesis_settings
from hypothesis.database import DirectoryBasedExampleDatabase

import django_bolt.logging.config as logging_config

# Suppress httpx2 INFO logs during tests
logging.getLogger("httpx2").setLevel(logging.WARNING)

# Hypothesis profiles. On CI, Hypothesis loads its own "ci" profile: the same
# examples on each run and no deadline. A test request takes a variable time,
# so the local profile has no deadline either.
hypothesis_settings.register_profile("default", deadline=None)
# The scheduled fuzz job (--hypothesis-profile=fuzz): new random examples,
# many more of them. The job keeps the database of failing examples.
hypothesis_settings.register_profile(
    "fuzz",
    deadline=None,
    derandomize=False,
    max_examples=5000,
    print_blob=True,
    database=DirectoryBasedExampleDatabase(".hypothesis/examples"),
)


@pytest.fixture(scope="session", autouse=True)
def _gil_stays_disabled():
    """Fail a free-threaded run when an import turns the GIL back on.

    CPython enables the GIL when it loads a C extension that does not declare
    free-threading support. The run then tests GIL behavior, not free threading.
    A run with PYTHON_GIL=1 asks for the GIL, so the check skips it.
    The bolt-mcp suite has a copy of this fixture.
    """
    yield
    if sysconfig.get_config_var("Py_GIL_DISABLED") and sys.flags.gil is None and sys._is_gil_enabled():
        pytest.fail(
            "An imported C extension enabled the GIL. A RuntimeWarning names the module. "
            "Find it in stderr at startup, or in the error of the test that imported it."
        )


# One database directory per test process (each xdist worker has its own).
# Django keeps this path for the life of the process. `pytest_unconfigure`
# removes the directory, and `django_db_setup` makes it again.
_DB_DIR = tempfile.mkdtemp(prefix="django_bolt_test_")


@pytest.fixture(scope="session", autouse=True)
def _gil_stays_disabled():
    """Fail a free-threaded run when an import turns the GIL back on.

    CPython enables the GIL when it loads a C extension that does not declare
    free-threading support. The run then tests GIL behavior, not free threading.
    A run with PYTHON_GIL=1 asks for the GIL, so the check skips it.
    The bolt-mcp suite has a copy of this fixture.
    """
    yield
    if sysconfig.get_config_var("Py_GIL_DISABLED") and sys.flags.gil is None and sys._is_gil_enabled():
        pytest.fail(
            "An imported C extension enabled the GIL. A RuntimeWarning names the module. "
            "Find it in stderr at startup, or in the error of the test that imported it."
        )


@pytest.fixture
def bolt_logging_state(capsys):
    """Restore the logging state of Django-Bolt after the test.

    ``setup_django_logging()`` puts a queue handler on the root logger and on
    the ``django``, ``django.server`` and ``django_bolt`` loggers. Its queue
    listener thread writes to the ``sys.stderr`` of the test, a stream that
    pytest closes at the end of the test. Without this fixture, the listener
    continues in the process. A record of a later test then fails on the closed
    stream, and ``logging`` writes "--- Logging error ---" to the stderr of that
    later test. Use this fixture in each test that calls ``setup_django_logging()``,
    for example through ``call_command("runbolt")``.

    The fixture requests ``capsys``, so the listener writes to the stream of
    ``capsys``. pytest closes ``capsys`` after this fixture. Thus the teardown
    stops the listener while its stream is open, and the listener can write
    the records that stay in the queue.
    """
    saved_loggers = [
        (logger, logger.handlers[:], logger.level, logger.propagate)
        for logger in map(logging.getLogger, ("", "django", "django.server", "django_bolt"))
    ]
    configured = logging_config._LOGGING_CONFIGURED
    listener = logging_config._QUEUE_LISTENER
    queue = logging_config._QUEUE
    listener_running = listener is not None and listener._thread is not None

    yield

    current = logging_config._QUEUE_LISTENER
    if current is not None and current is not listener and current._thread is not None:
        current.stop()
    # setup_django_logging(force=True) stops the listener that was running before the test.
    if listener_running and listener._thread is None:
        listener.start()
    logging_config._LOGGING_CONFIGURED = configured
    logging_config._QUEUE_LISTENER = listener
    logging_config._QUEUE = queue
    for logger, handlers, level, propagate in saved_loggers:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate


def pytest_configure(config):
    """Configure Django settings for pytest-django."""
    import django  # noqa: PLC0415
    from django.conf import settings  # noqa: PLC0415

    # Skip configuration if DJANGO_SETTINGS_MODULE is already set
    # This allows specific test modules to use their own Django settings
    if os.getenv("DJANGO_SETTINGS_MODULE"):
        return

    if not settings.configured:
        # Configure with all apps including admin to support all tests
        # The admin apps don't significantly impact non-admin tests
        settings.configure(
            DEBUG=True,
            SECRET_KEY="test-secret-key-global",
            ALLOWED_HOSTS=["*"],
            INSTALLED_APPS=[
                "django.contrib.admin",
                "django.contrib.auth",
                "django.contrib.contenttypes",
                "django.contrib.sessions",
                "django.contrib.messages",
                "django.contrib.staticfiles",
                "django_bolt",
                "django_bolt.auth.revocation_db",
            ],
            MIDDLEWARE=[
                "django.middleware.security.SecurityMiddleware",
                "django.contrib.sessions.middleware.SessionMiddleware",
                "django.middleware.common.CommonMiddleware",
                "django.middleware.csrf.CsrfViewMiddleware",
                "django.contrib.auth.middleware.AuthenticationMiddleware",
                "django.contrib.messages.middleware.MessageMiddleware",
                "django.middleware.clickjacking.XFrameOptionsMiddleware",
            ],
            ROOT_URLCONF="tests.admin_tests.urls",
            TEMPLATES=[
                {
                    "BACKEND": "django.template.backends.django.DjangoTemplates",
                    "DIRS": [],
                    "OPTIONS": {
                        "context_processors": [
                            "django.template.context_processors.debug",
                            "django.template.context_processors.request",
                            "django.contrib.auth.context_processors.auth",
                            "django.contrib.messages.context_processors.messages",
                        ],
                        "loaders": [
                            "django.template.loaders.app_directories.Loader",
                            (
                                "django.template.loaders.locmem.Loader",
                                {
                                    "test_dashboard.html": "<html><body><h1>{{ title }}</h1></body></html>",
                                    "test_static_page.html": """{% load static %}
<!DOCTYPE html>
<html>
<head>
    <title>{{ title }}</title>
    <link rel="stylesheet" href="{% static 'css/style.css' %}">
</head>
<body>
    <h1>{{ title }}</h1>
    <script src="{% static 'js/app.js' %}"></script>
</body>
</html>""",
                                },
                            ),
                        ],
                    },
                },
            ],
            DATABASES={
                "default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    # A file, not :memory:, so that threads share the database.
                    # Concurrent workers sharing one SQLite file fail with
                    # locked-database, UNIQUE and FK errors, so each has its own.
                    "NAME": os.path.join(_DB_DIR, "db.sqlite3"),
                }
            },
            USE_TZ=True,
            LANGUAGE_CODE="en-us",
            TIME_ZONE="UTC",
            USE_I18N=True,
            STATIC_URL="/static/",
            DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        )
        # Setup Django apps so ExceptionReporter works
        django.setup()


@pytest.fixture(scope="session")
def django_db_setup(django_db_blocker):
    """
    Ensure database migrations are run before any tests that use the database.
    This creates the auth_user table and other Django core tables.
    Also creates test model tables (Article, etc.).

    Note: We skip the default django_db_setup to have better control over test database.
    """
    import os  # noqa: PLC0415

    from django.conf import settings  # noqa: PLC0415
    from django.core.management import call_command  # noqa: PLC0415
    from django.db import connection  # noqa: PLC0415

    with django_db_blocker.unblock():
        # Ensure test database directory exists
        db_path = settings.DATABASES["default"]["NAME"]
        if db_path and db_path != ":memory:":
            db_dir = os.path.dirname(db_path)
            if db_dir:
                os.makedirs(db_dir, exist_ok=True)

        # Run migrations to create all necessary tables
        call_command("migrate", "--run-syncdb", verbosity=0)

        # Create test model tables manually since they're not in migrations
        # migrate --run-syncdb can already create them; create only the missing ones.
        with connection.schema_editor() as schema_editor:
            from .test_models import (  # noqa: PLC0415
                Article,
                Author,
                BlogPost,
                CaseInsensitiveRevokedToken,
                Comment,
                Country,
                Document,
                Note,
                Notebook,
                Release,
                ShortJtiRevokedToken,
                Tag,
                User,
                UserBadge,
                UserProfile,
                UserSecret,
            )

            models = [
                Article,
                Author,
                Tag,
                BlogPost,
                Comment,
                User,
                UserProfile,
                UserBadge,
                UserSecret,
                Note,
                Notebook,
                Document,
                Release,
                Country,
                ShortJtiRevokedToken,
                CaseInsensitiveRevokedToken,
            ]
            for model in models:
                # Check if table already exists
                if model._meta.db_table not in connection.introspection.table_names():
                    schema_editor.create_model(model)


@pytest.fixture
def transactional_db(request):
    """Give a transactional database, also when a test gets this fixture with ``getfixturevalue``.

    pytest-django looks for ``transactional_db`` only in the fixtures of the test signature.
    Without this override, a test that gets it with ``getfixturevalue`` runs in one transaction, as for ``db``.
    An async ORM call writes on the connection of an ORM pool thread, so the rollback does not undo its rows.
    The next transactional test then starts with these rows (#941).
    Thus the override gives such a test the marker ``django_db(transaction=True)`` before pytest-django reads it.
    """
    from django.db import connection  # noqa: PLC0415

    if "transactional_db" not in request.fixturenames:
        request.node.add_marker(pytest.mark.django_db(transaction=True))
    request.getfixturevalue("_django_db_helper")
    # pytest-django sets up the database one time for each test, at the first request.
    # A test with db or a django_db marker got its database before this fixture.
    if connection.in_atomic_block:
        pytest.fail(
            "transactional_db came after db or django_db: the test already runs in one transaction. "
            "Put transactional_db in the test signature, or use django_db(transaction=True)."
        )


def pytest_unconfigure(config):
    """Remove the database directory at the end of the session.

    mutmut ends each child process with `os._exit`, which skips atexit
    handlers. A later session in the same process opens a new database at the
    same path, so the connections of this thread close first.
    """
    from django.db import connections  # noqa: PLC0415

    from django_bolt import concurrency  # noqa: PLC0415

    from .thread_pools import shutdown_closing_connections  # noqa: PLC0415

    # A session can open SQLite on both long-lived pools, for example when
    # SessionMiddleware saves a response. The main thread cannot see those
    # connections. Close them on their owners before removing the database.
    for name in ("_orm_executor", "_default_executor"):
        pool = getattr(concurrency, name)
        if pool is not None:
            setattr(concurrency, name, None)
            shutdown_closing_connections(pool)
    connections.close_all()
    shutil.rmtree(_DB_DIR, ignore_errors=True)
