"""Upstream ORM cases covering PostgreSQL, contrib apps, forms and serializers."""

from __future__ import annotations

import os
import time

import django

# In Django 5.2 translation.override() wraps AdminTests in a function.
# Loading it by name constructs a nonexistent runTest. Let Django discover
# the module as in runtests.py, including the database and serializer tests.
_TIMEZONES = (
    ("timezones.tests",)
    if django.VERSION < (6, 0)
    else ("timezones.tests.AdminTests", "timezones.tests.LegacyFormsTests", "timezones.tests.NewFormsTests")
)

# Keep the upstream TestCase implementations, including their fixtures, custom
# fields, authentication backends, and assertions on the returned objects.
SCOPE = (
    "admin_changelist.tests.ChangeListTests",
    "admin_changelist.tests.GetAdminLogTests",
    "admin_filters",
    "admin_ordering",
    "auth_tests.test_auth_backends.CustomPermissionsUserModelBackendTest",
    "auth_tests.test_auth_backends.CustomUserModelBackendAuthenticateTest",
    "auth_tests.test_auth_backends.ExtensionUserModelBackendTest",
    "auth_tests.test_auth_backends.ModelBackendTest",
    "auth_tests.test_auth_backends.UUIDUserTests",
    "auth_tests.test_models",
    "backends.postgresql.test_compilation",
    "backends.tests.DBConstraintTestCase",
    "backends.tests.DateQuotingTest",
    "backends.tests.FkConstraintsTests",
    "backends.tests.LastExecutedQueryTest",
    "backends.tests.LongNameTest",
    "backends.tests.SequenceResetTest",
    "contenttypes_tests.test_fields",
    "contenttypes_tests.test_models",
    "contenttypes_tests.test_order_with_respect_to",
    "contenttypes_tests.test_views",
    "db_functions.comparison",
    "db_functions.window",
    "delete_regress.tests.DeleteCascadeTransactionTests",
    "delete_regress.tests.DeleteLockingTest",
    "empty",
    "fixtures.tests.CircularReferenceTests",
    "fixtures.tests.ForwardReferenceTests",
    "fixtures_model_package",
    "fixtures_regress.tests.M2MNaturalKeyFixtureTests",
    "fixtures_regress.tests.NaturalKeyFixtureOnOtherDatabaseTests",
    "fixtures_regress.tests.NaturalKeyFixtureTests",
    "flatpages_tests.test_templatetags",
    "inline_formsets",
    "max_lengths",
    "proxy_models.tests.ProxyModelAdminTests",
    "serializers.test_json",
    "serializers.test_jsonl",
    "serializers.test_xml",
    "serializers.test_yaml",
    "sessions_tests.tests.DatabaseSessionTests",
    "sites_framework",
    "sites_tests.tests.SitesFrameworkTests",
    "str",
    "swappable_models",
    *_TIMEZONES,
    "unmanaged_models",
)

# The generic foreign key ordering suite imports a shared base class.
SUPPORT_APPS = ("order_with_respect_to",)

# A committed-fixture test must see the same auth, content type and site
# registries that Django uses. Limit each flush to those dependencies.
_AUTH = ("django.contrib.auth", "django.contrib.contenttypes")
_ADMIN = (
    *_AUTH,
    "django.contrib.admin",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
)
DEPENDENCIES = {
    "admin_changelist": _ADMIN,
    "admin_filters": _ADMIN,
    "admin_ordering": _ADMIN,
    "auth_tests": (*_AUTH, "django.contrib.sessions"),
    "contenttypes_tests": (*_AUTH, "django.contrib.sites"),
    "fixtures": (*_AUTH, "django.contrib.sites"),
    "fixtures_regress": _AUTH,
    "flatpages_tests": (*_AUTH, "django.contrib.sites", "django.contrib.flatpages"),
    "proxy_models": _ADMIN,
    "sessions_tests": ("django.contrib.sessions",),
    "sites_framework": ("django.contrib.sites",),
    "sites_tests": ("django.contrib.sites",),
    "swappable_models": _AUTH,
    "timezones": _ADMIN,
}

SYNC_TESTS = (
    "admin_changelist.tests.ChangeListTests.test_builtin_lookup_in_search_fields",
    "admin_filters.tests.ListFiltersTests.test_allvaluesfieldlistfilter",
    "contenttypes_tests.test_fields.GenericForeignKeyTests.test_clear_cached_generic_relation",
    "db_functions.comparison.test_cast.CastTests.test_cast_from_db_date_to_datetime",
    "flatpages_tests.test_templatetags.FlatpageTemplateTagTests.test_get_flatpages_with_prefix",
    "inline_formsets.tests.DeletionTests.test_add_form_deletion_when_invalid",
    "serializers.test_json.JsonSerializerTestCase.test_custom_field_serialization",
    "unmanaged_models.tests.SimpleTests.test_simple",
)


def configure(settings):
    """Install the contrib dependencies used by Django's own test runner."""
    # settings.configure() skips the normal django.conf.Settings time zone
    # setup. The admin date filter compares date.today() and localtime().
    if hasattr(time, "tzset") and settings.TIME_ZONE:
        os.environ["TZ"] = settings.TIME_ZONE
        time.tzset()

    settings.INSTALLED_APPS.extend(
        (
            "django.contrib.sessions",
            "django.contrib.messages",
            "django.contrib.flatpages",
            "django.contrib.admin.apps.SimpleAdminConfig",
            "django.contrib.staticfiles",
        )
    )
    settings.MIGRATION_MODULES.update(admin=None, sessions=None, db_functions=None)
    settings.STATIC_URL = "static/"
    settings.MIDDLEWARE = [
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.middleware.common.CommonMiddleware",
        "django.middleware.csrf.CsrfViewMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ]
    settings.TEMPLATES[0].update(
        APP_DIRS=True,
        OPTIONS={
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ]
        },
    )
