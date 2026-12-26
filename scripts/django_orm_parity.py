"""Run Django's upstream ORM tests against Django and then Bolt.

Run with the built wheel installed and DJANGO_BOLT_TEST_POSTGRES_DSN set:
    uv run --no-sync python scripts/django_orm_parity.py
    uv run --no-sync python scripts/django_orm_parity.py --standalone --server-binding --writes
    uv run --no-sync python scripts/django_orm_parity.py --native
    uv run --no-sync python scripts/django_orm_parity.py --native --standalone --compiler --server-binding --writes
    uv run --no-sync python scripts/django_orm_parity.py --transactions --standalone --server-binding --writes
    uv run --no-sync python scripts/django_orm_parity.py --connections --owned --standalone --compiler --writes --require-native
    uv run --no-sync python scripts/django_orm_parity.py --postgres --standalone --server-binding --writes
    uv run --no-sync python scripts/django_orm_parity.py --extended --server-binding
    uv run --no-sync python scripts/django_orm_parity.py --extra --server-binding --writes
    uv run --no-sync python scripts/django_orm_parity.py --owned --extra --standalone --compiler --writes --require-native
    uv run --no-sync python scripts/django_orm_parity.py --models --standalone --compiler --server-binding --writes

The --extra selection is independent of the focused and --extended suites.
Use --models for fields, forms, sessions, database routing, and time zones.
It also runs some of the focused field and deletion cases in their modules.
Install Pillow to run Django's optional ImageField cases in this selection.
Use --postgres for the PostgreSQL suite, SHA functions and generated columns.
It needs ICU collations and permission to install PostgreSQL extensions.
Use --connections with --owned and Django's default client binding. These
tests use the enclosing TestCase transaction to check cursor lifetimes and
defer constraints while loading serialized data. The server-side cursor tests
switch between client and server binding within the test itself.
Both --transactions and --postgres enable compiler checks.
Use --transactions to dispatch the complete transaction and commit hook
suites via one sync_to_async call. This preserves Django's transaction state
across setup, each test body, and cleanup.
Use --compiler to dispatch whole synchronous test bodies via sync_to_async.
No QuerySet calls in those tests are rewritten to their async equivalents.
Use --owned to dispatch the entire suite, including fixtures, in one call.
This preserves Django's test classes and transactions. The strict check
accepts successful Rust statements on those same connections in this mode.
Report compiler calls separately from statements sent to PostgreSQL.
Use --native to build QuerySets on the loop and require native SELECTs.
With --native, --compiler evaluates those QuerySets via sync_to_async(list).
Combine --native and --writes to require PostgreSQL execution of native
inserts, updates, bulk updates and fast deletes.
Use --native --disable-native for a negative control. The run must fail.
Use --require-native with any suite to check every SQL statement sent by
Bolt during the test methods, including statements that the server rejects.
With --writes, also reject ORM cursors and executor calls to Django’s SQL
compiler that bypass interception, even when an empty result needs no cursor.
Use --report PATH to save matched method identities and statement counts.
The loop_submitted count includes every queue attempt. loop_stale_retries
counts additional attempts for a read closed before PostgreSQL received it.
local_completed counts submissions that ran their original SQL successfully.
When a wrapper repeats that execution, local_repeated_completed records the
extra successes without increasing the number of ORM submissions.
Use --writes to exercise the on-loop transaction callbacks.
Use --standalone to register django_bolt.orm and run the same operations
on standard asyncio loops without starting a Bolt API or worker.

The database user needs CREATEDB. Django creates and drops a randomly named
test database for each run. The tests come from the locked Django sdist.
The native, transaction, PostgreSQL, extended, models and extra suites also
accept Django 5.2.20 and 6.0.11, as does --additional. Connection tests
always require --owned.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import inspect
import io
import json
import multiprocessing
import os
import re
import secrets
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import warnings
from asyncio.events import _get_running_loop
from collections import Counter, defaultdict
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from functools import partial, wraps
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest import TestCase as UnitTestCase
from unittest import TestSuite, TextTestResult
from unittest.mock import patch

import django
from asgiref.sync import sync_to_async
from django.conf import global_settings, settings
from django.db import connections
from django.db.backends.postgresql import compiler
from django.db.backends.signals import connection_created
from django.db.backends.utils import CursorWrapper
from django.db.models import Model, QuerySet
from django.db.models.manager import BaseManager
from django.db.models.sql.query import Query
from django.test import TestCase, override_settings
from django.test.runner import DiscoverRunner
from django.test.utils import iter_test_cases
from django.utils import timezone
from django.utils.deprecation import RemovedAfterNextVersionWarning, RemovedInNextVersionWarning
from psycopg.conninfo import conninfo_to_dict
from sqlparse import lexer, tokens

urlpatterns = []
SUITES = [f"async.test_async_{name}" for name in ("queryset", "model_methods", "related_managers", "shortcuts")]
# Upstream sync tests with real reads. Keep Django's fixtures, expressions,
# converters, and assertions. Bolt runs their row fetches and aggregates.
PREFETCH_CASE = "prefetch_related.tests"
SYNC_CASES = {
    "prefetch_related.tests.PrefetchRelatedTests": """
        m2m_forward m2m_reverse foreignkey_forward foreignkey_reverse
        onetoone_reverse_no_match onetoone_reverse_with_to_field_pk
        m2m_then_m2m foreign_key_then_m2m reverse_one_to_one_then_m2m
        fetch_mode_copied_fetching_one fetch_mode_copied_fetching_many fetch_mode_raise
        survives_clone len bool count exists in_and_prefetch_related clear overriding_prefetch get
        attribute_error invalid_final_lookup forward_m2m_to_attr_conflict reverse_m2m_to_attr_conflict
        m2m_then_reverse_fk_object_ids m2m_then_m2m_object_ids m2m_then_reverse_one_to_one_object_ids
        filter_deferred named_values_list m2m_join_reuse prefetch_queryset_child_class
    """,
    "prefetch_related.tests.PrefetchLimitTests": "m2m_forward m2m_reverse foreignkey_reverse reverse_ordering empty_order",
    "prefetch_related.tests.MultiDbTests": """
        using_is_honored_fkey using_is_honored_m2m using_is_honored_custom_qs using_is_honored_inheritance
        forward_fk_prefetch_custom_queryset_uses_parent_database reverse_o2o_prefetch_custom_queryset_uses_parent_database
    """,
    "prefetch_related.tests.GenericRelationTests": """
        prefetch_GFK prefetch_GFK_nonint_pk prefetch_GFK_uuid_pk prefetch_GFK_uses_prepped_primary_key
        prefetch_GFK_fk_pk traverse_GFK nullable_GFK generic_relation charfield_GFK custom_queryset
        deleted_GFK reverse_generic_relation
    """,
    "prefetch_related.tests.MultiTableInheritanceTest": """
        foreignkey foreignkey_to_inherited m2m_to_inheriting_model parent_link_prefetch
    """,
    "prefetch_related.tests.PrefetchRelatedMTICacheTests": """
        parent_fk_available_in_child grandparent_fk_available_in_child
        parent_m2m_available_in_child grandparent_m2m_available_in_child
    """,
    "prefetch_related.tests.DirectPrefetchedObjectCacheReuseTests": """
        detect_is_fetched detect_is_fetched_with_to_attr prefetch_reverse_foreign_key
    """,
    "prefetch_related.tests.ReadPrefetchedObjectsCacheTests": "retrieves_results_from_prefetched_objects_cache",
    "prefetch_related.tests.LookupOrderingTest": "order",
    "prefetch_related.tests.NullableTest": "prefetch_nullable in_bulk traverse_nullable",
    "prefetch_related.tests.ForeignKeyToFieldTest": "foreignkey m2m",
    "prefetch_related.tests.NestedPrefetchTests": "nested_prefetch_is_not_overwritten_by_related_object",
    "prefetch_related.tests.CustomPrefetchTests": """
        nested_prefetch_related_with_duplicate_prefetcher nested_prefetch_related_with_duplicate_prefetch_and_depth
        ambiguous m2m reverse_m2m m2m_through_fk o2m_through_m2m
        traverse_single_item_property traverse_multiple_items_property custom_qs
        nested_prefetch_related_are_not_overwritten to_attr_doesnt_cache_through_attr_as_list
        to_attr_cached_property filter_deferred
    """,
    "bulk_create.tests.BulkCreateTests": """
        simple long_non_ascii_text long_and_short_text explicit_batch_size
        large_batch_mixed ignore_conflicts_ignore update_conflicts_unique_fields
        update_conflicts_unique_fields_pk update_conflicts_unique_fields_update_fields_db_column
        update_conflicts_unique_two_fields_unique_fields_both
    """,
    "custom_managers.tests.CustomManagerTests": "abstract_model_with_custom_manager_name",
    "delete.tests.DeletionTests": "queryset_delete_returns_num_rows model_delete_returns_num_rows",
    "save_delete_hooks.tests.SaveDeleteHookTests": "basic",
    "delete_regress.tests.DeleteTests": "meta_ordered_delete",
    "get_or_create.tests.GetOrCreateTests": "get_or_create_redundant_instance",
    "queries.test_bulk_update.BulkUpdateNoteTests": "set_mixed_fields_to_null functions",
    "update.tests.AdvancedTests": "update update_multiple_objects update_fk update_multiple_fields",
    "queries.tests.Queries1Tests": """
        ticket1050 ticket1801 ticket2306 order_by_rawsql exclude nested_exclude
        order_by_related_field_transform filter_by_related_field_transform
    """,
    "queries.tests.ExistsSql": "exists distinct_exists sliced_distinct_exists ticket_18414",
    "queries.test_qs_combinators.QuerySetSetOperationTests": """
        count_union count_union_with_select_related count_difference count_intersection
        exists_union exists_intersection exists_difference
    """,
    "composite_pk.tests.CompositePKTests": """
        in_bulk_batching in_bulk_values in_bulk_values_field in_bulk_values_fields
        in_bulk_values_list in_bulk_values_list_multiple_fields in_bulk_values_list_fields_are_pk
        in_bulk_values_list_flat in_bulk_values_list_flat_pk in_bulk_values_list_flat_tenant
    """,
    "composite_pk.test_filter.CompositePKFilterTests": "filter_and_count_user_by_pk",
    "composite_pk.test_filter.CompositePKFilterTupleLookupFallbackTests": """
        filter_and_count_user_by_pk outer_ref_pk_filter_on_pk_exact
    """,
    "lookup.tests.LookupTests": """
        in_bulk in_bulk_with_field in_bulk_meta_constraint in_bulk_preserve_ordering in_bulk_distinct_field
        in_bulk_values_fields in_bulk_values_pks in_bulk_values_list_flat_field
        in_bulk_values_list_named_fields_alternative_field in_bulk_values_list_fields
        count exists iterator values_iterator lookup_int_as_str lookup_date_as_str in in_iterator_rhs escaping exclude
        values_single_field values_two_fields values_extra values_relations
        values_list_single_field values_list_flat_order_by values_list_extra values_list_relations
    """,
    "annotations.tests.NonAggregateAnnotationTestCase": """
        basic_annotation basic_f_annotation joined_annotation joined_transformed_annotation
        mixed_type_annotation_date_interval mixed_type_annotation_numbers
        full_expression_annotation filter_annotation
        decimal_annotation filter_decimal_annotation filter_annotation_with_f
        aggregate_over_annotation distinct_on_with_annotation
    """,
    "aggregation.tests.AggregateTestCase": """
        single_aggregate multiple_aggregates filter_aggregate related_aggregate
        aggregate_multi_join aggregate_alias aggregate_transform aggregate_join_transform
        annotate_basic annotate_defer_select_related annotate_m2m annotate_values
        avg_duration_field sum_duration_field sum_distinct_aggregate
        avg_decimal_field annotate_values_list aggregate_over_complex_annotation
    """,
    "model_fields.test_binaryfield.BinaryFieldTests": "set_and_retrieve filter",
    "model_fields.test_uuid.TestSaveLoad": "uuid_instance str_instance_no_hyphens null_handling",
    "model_fields.test_decimalfield.DecimalFieldTests": """
        filter_with_strings save_without_float_conversion fetch_from_db_without_float_rounding
        roundtrip_with_trailing_zeros large_integer_precision
    """,
    "model_fields.test_jsonfield.TestSaveLoad": "dict list realistic_object primitives",
    "model_fields.test_jsonfield.TestQuerying": """
        exact exact_complex ordering_by_transform key_transform_expression nested_key_transform_on_subquery
    """,
}
SYNC_TESTS = [f"{cls}.test_{name}" for cls, names in SYNC_CASES.items() for name in names.split()]
SUITES.extend(SYNC_TESTS)
# These sync tests have no separate read to verify, so require the exact
# on-loop writes below and retain the upstream assertions about their effects.
WRITE_ONLY_TESTS = [
    "delete.tests.FastDeleteTests.test_fast_delete_instance_set_pk_none",
    "get_or_create.tests.UpdateOrCreateTests.test_create_twice",
    "queries.test_bulk_update.BulkUpdateTests.test_updated_rows_when_passing_duplicates",
]
SUITES.extend(WRITE_ONLY_TESTS)
# The selected upstream cases use only atomic(), create(), and on_commit()
# inside their blocks. Count completed statements even if later rolled back.
ATOMIC_TESTS = {
    "transactions.tests.AtomicTests.test_commit": 1,
    "transactions.tests.AtomicTests.test_rollback": 1,
    "transactions.tests.AtomicTests.test_nested_commit_commit": 2,
    "transactions.tests.AtomicTests.test_nested_commit_rollback": 2,
    "transactions.tests.AtomicTests.test_nested_rollback_commit": 2,
    "transactions.tests.AtomicTests.test_nested_rollback_rollback": 2,
    "transaction_hooks.tests.TestConnectionOnCommit.test_delays_execution_until_after_transaction_commit": 1,
    "transaction_hooks.tests.TestConnectionOnCommit.test_does_not_execute_if_transaction_rolled_back": 1,
    "transaction_hooks.tests.TestConnectionOnCommit.test_executes_only_after_final_transaction_committed": 1,
    "transaction_hooks.tests.TestConnectionOnCommit.test_discards_hooks_from_rolled_back_savepoint": 3,
    "transaction_hooks.tests.TestConnectionOnCommit.test_no_hooks_run_from_failed_transaction": 1,
    "transaction_hooks.tests.TestConnectionOnCommit.test_runs_hooks_in_order_registered": 3,
    "transaction_hooks.tests.TestConnectionOnCommit.test_hooks_cleared_after_rollback": 2,
}
SUITES.extend(ATOMIC_TESTS)
# These comparisons should stop at compilation without sending SQL.
NO_SQL_TESTS = [
    "composite_pk.test_filter.CompositePKFilterTupleLookupFallbackTests.test_outer_ref_pk_filter_on_pk_comparison_unsupported",
    "queries.test_qs_combinators.QuerySetSetOperationTests.test_count_union_empty_result",
    "queries.test_qs_combinators.QuerySetSetOperationTests.test_exists_union_empty_result",
]
SUITES.extend(NO_SQL_TESTS)
# This test turns DEBUG on. Django logs bound values on its own connection,
# which requires Bolt's synchronous fallback with server-side binding.
SUITES.append("prefetch_related.tests.MultiTableInheritanceTest.test_child_link_prefetch")
EXTENDED = "--extended" in sys.argv
EXTRA = "--extra" in sys.argv
MODELS = "--models" in sys.argv
WRITES = "--writes" in sys.argv
STANDALONE = "--standalone" in sys.argv
POSTGRES = "--postgres" in sys.argv
CONTRIB = "--additional" in sys.argv
ADDITIONAL = EXTRA or MODELS or POSTGRES or CONTRIB
COMPILER = "--compiler" in sys.argv or POSTGRES or CONTRIB
NATIVE = "--native" in sys.argv
TRANSACTIONS = "--transactions" in sys.argv
CONNECTIONS = "--connections" in sys.argv
if EXTENDED:
    modules = [
        "queries",
        "lookup",
        "aggregation",
        "annotations",
        "expressions",
        "expressions_case",
        "expressions_window",
        "many_to_one",
        "many_to_many",
        "select_related",
        "select_related_regress",
        "select_related_onetoone",
        "one_to_one",
        "many_to_one_null",
        "filtered_relation",
        "m2m_multiple",
        "m2m_recursive",
        "m2m_intermediary",
        "custom_managers",
        "model_inheritance",
        "generic_relations",
        "prefetch_related",
        "custom_lookups",
        "get_earliest_or_latest",
        "ordering",
        "distinct_on_fields",
        "defer",
        "defer_regress",
        "null_queries",
        "queryset_pickle",
        "basic",
        "aggregation_regress",
        "dates",
        "datetimes",
        "extra_regress",
        "composite_pk",
        "bulk_create",
        "custom_columns",
        "custom_methods",
        "custom_pk",
        "datatypes",
        "field_defaults",
        "field_subclassing",
        "force_insert_update",
        "foreign_object",
        "from_db_value",
        "generic_relations_regress",
        "get_or_create",
        "known_related_objects",
        "m2m_regress",
        "m2m_through",
        "m2m_through_regress",
        "m2o_recursive",
        "managers_regress",
        "model_inheritance_regress",
        "model_regress",
        "nested_foreign_keys",
        "null_fk",
        "null_fk_ordering",
        "or_lookups",
        "order_with_respect_to",
        "raw_query",
        "reserved_names",
        "reverse_lookup",
        "save_delete_hooks",
        "select_for_update",
        "string_lookup",
        "update",
        "update_only_fields",
        "xor_lookups",
    ]
    SUITES = [suite for suite in SUITES if suite.split(".")[0] not in modules]
    SUITES.extend(modules)
    if django.VERSION < (6, 1):
        # The precision regression case first shipped in Django 6.1.
        SUITES.remove("model_fields.test_decimalfield.DecimalFieldTests.test_large_integer_precision")

if EXTRA:
    # Separate test database to avoid adding more tables to every fixture
    # flush in --extended. These labels have no overlap with that suite.
    ATOMIC_TESTS = {
        "transaction_hooks.tests.TestConnectionOnCommit.test_" + name: count
        for name, count in {
            "executes_immediately_if_no_transaction": 1,
            "inner_savepoint_rolled_back_with_outer": 2,
            "inner_savepoint_does_not_affect_outer": 1,
            "hooks_cleared_after_successful_commit": 2,
            "error_in_hook_doesnt_prevent_clearing_hooks": 1,
            "db_query_in_hook": 1,
            "robust_if_no_transaction": 1,
            "robust_if_no_transaction_with_callback_as_partial": 1,
            "robust_transaction": 1,
            "robust_transaction_with_callback_as_partial": 1,
        }.items()
        if django.VERSION >= (6, 1) or not name.endswith("_with_callback_as_partial")
    }
    SUITES = [
        "constraints.tests.UniqueConstraintTests",
        "db_functions.datetime",
        "db_functions.json",
        "db_functions.math",
        "db_functions.tests",
        *(["db_functions.test_uuid"] if django.VERSION >= (6, 1) else []),
        "delete.tests.OnDeleteTests",
        "delete_regress.tests.DeleteCascadeTests",
        "delete_regress.tests.ProxyDeleteTest",
        "get_object_or_404",
        "m2m_and_m2o",
        "model_options.test_default_related_name",
        "validation.test_constraints",
        "validation.test_unique.PerformUniqueChecksTest",
        *ATOMIC_TESTS,
    ]
    SYNC_TESTS = [
        "db_functions.tests.FunctionTests.test_nested_function_ordering",
        "delete.tests.OnDeleteTests.test_auto",
        "delete_regress.tests.DeleteCascadeTests.test_generic_relation_cascade",
        "get_object_or_404.tests.GetObjectOr404Tests.test_get_object_or_404",
        "m2m_and_m2o.tests.RelatedObjectTests.test_m2m_and_m2o",
        "model_options.test_default_related_name.DefaultRelatedNameTests.test_default_related_name",
        "validation.test_constraints.PerformConstraintChecksTest.test_full_clean_with_unique_constraints",
    ]

if MODELS:
    # Keep these fixture-heavy modules out of the --extended database.
    # Exclude the SHA functions and generated-field tests that require
    # PostgreSQL extensions or ICU collations.
    field_modules = """
        autofield binaryfield booleanfield charfield datetimefield decimalfield
        durationfield field_flags filefield filepathfield floatfield foreignkey
        genericipaddressfield imagefield integerfield jsonfield manytomanyfield mixins
        promises slugfield textfield uuid
    """
    text_functions = "chr concat left length lower md5 ord pad repeat replace reverse right strindex substr trim upper"
    ATOMIC_TESTS = {}
    SUITES = [
        "async.test_async_auth",
        "async.tests.DatabaseConnectionTest",
        "constraints.tests.BaseConstraintTests",
        "constraints.tests.CheckConstraintTests",
        *("db_functions.text.test_" + name for name in text_functions.split()),
        "delete.tests.DeletionTests",
        "delete.tests.FastDeleteTests",
        "delete_regress.tests.DeleteTests",
        "delete_regress.tests.DeleteDistinct",
        "delete_regress.tests.LargeDeleteTests",
        "delete_regress.tests.Ticket19102Tests",
        "delete_regress.tests.SetCallableCollectorDefaultTests",
        "delete_regress.tests.SetQueryCountTests",
        "m2m_signals",
        "model_enums",
        "model_fields.tests",
        "model_fields.test_generatedfield.BaseGeneratedFieldTests",
        *("model_fields.test_" + name for name in field_modules.split()),
        "model_forms",
        "model_formsets",
        "model_formsets_regress",
        "model_meta",
        "model_package",
        "model_utils",
        "multiple_database",
        "mutually_referential",
        "pagination",
        "properties",
        "proxy_model_inheritance",
        "proxy_models.tests.ProxyModelTests",
        "signals",
        "timezones.tests.LegacyDatabaseTests",
        "timezones.tests.NewDatabaseTests",
        "timezones.tests.ForcedTimeZoneDatabaseTests",
        "validation.tests",
    ]
    SYNC_TESTS = [
        "async.test_async_auth.AsyncAuthTest.test_aauthenticate",
        "db_functions.text.test_chr.ChrTests.test_annotate",
        "model_fields.test_filefield.FileFieldTests.test_defer",
        "model_fields.test_jsonfield.TestQuerying.test_key_values_boolean",
        "model_fields.test_textfield.TextFieldTests.test_emoji",
        "model_forms.test_modelchoicefield.ModelChoiceFieldTests.test_basics",
        "multiple_database.tests.QueryTestCase.test_select_related",
        # Django added AsyncPaginator in 6.0. The full pagination module
        # runs on every release. Require a loop read from an existing case.
        "pagination.tests.ModelPaginationTests.test_aget_object_list"
        if django.VERSION >= (6, 0)
        else "pagination.tests.ModelPaginationTests.test_page_getitem",
        "proxy_models.tests.ProxyModelTests.test_select_related",
        "timezones.tests.LegacyDatabaseTests.test_auto_now_and_auto_now_add",
    ]

if POSTGRES:
    SUITES = [
        "postgres_tests",
        *(f"db_functions.text.test_sha{bits}" for bits in (1, 224, 256, 384, 512)),
        "model_fields.test_generatedfield.StoredGeneratedFieldTests",
        "model_fields.test_generatedfield.VirtualGeneratedFieldTests",
    ]
    ATOMIC_TESTS = {}
    SYNC_TESTS = [
        "db_functions.text.test_sha256.SHA256Tests.test_transform",
        "model_fields.test_generatedfield.StoredGeneratedFieldTests.test_bulk_update",
        "postgres_tests.test_aggregates.TestAggregateDistinct.test_jsonb_agg_distinct_true",
        "postgres_tests.test_array.TestQuerying.test_contains",
        "postgres_tests.test_hstore.SimpleTests.test_array_field",
        "postgres_tests.test_ranges.TestQuerying.test_bound_type",
        "postgres_tests.test_search.MultipleFieldsTest.test_config_from_field_explicit",
        "postgres_tests.test_trigram.TrigramTest.test_trigram_concat_precedence",
    ]

# Each of the methods Bolt replaces must complete a read. Check both
# calls for cases that also query an empty set, and cache reuse for acount.
if CONTRIB:
    if __package__:
        from . import django_orm_additional as contrib
    else:
        import django_orm_additional as contrib

    SUITES = list(contrib.SCOPE)
    SYNC_TESTS = list(contrib.SYNC_TESTS)
    ATOMIC_TESTS = {}


READS = {
    "test_async_iteration": 1,
    "test_aiterator": 1,
    "test_aiterator_prefetch_related": 2,
    "test_acount": 1,
    "test_acount_cached_result": 1,
    "test_aget": 1,
    "test_acreate": 1,
    "test_aupdate": 1,
    "test_abulk_update": 2,
    "test_acontains": 2,
    "test_aearliest": 2,
    "test_alatest": 2,
    "test_ain_bulk": 3,
    "test_afirst": 2,
    "test_alast": 2,
    "test_aaggregate": 1,
    "test_aexists": 2,
}


# Count successful INSERT, UPDATE and DELETE statements, including a zero-row
# UPDATE. Sequences distinguish a fallback or a replay from the expected write.
WRITE_SQL = {
    "async.test_async_model_methods.AsyncModelOperationTest.test_asave": "UPDATE",
    "async.test_async_queryset.AsyncQuerySetTest.test_acreate": "INSERT",
    "async.test_async_queryset.AsyncQuerySetTest.test_aupdate": "UPDATE",
    "async.test_async_queryset.AsyncQuerySetTest.test_abulk_update": "UPDATE",
    "async.test_async_queryset.AsyncQuerySetTest.test_aget_or_create": "INSERT",
    "async.test_async_queryset.AsyncQuerySetTest.test_aupdate_or_create": "UPDATE INSERT INSERT",
    "async.test_async_queryset.AsyncQuerySetTest.test_adelete": "DELETE DELETE DELETE",
    "async.test_async_model_methods.AsyncModelOperationTest.test_adelete": "DELETE DELETE DELETE",
    "bulk_create.tests.BulkCreateTests.test_large_batch_mixed": "INSERT INSERT",
    "bulk_create.tests.BulkCreateTests.test_ignore_conflicts_ignore": "INSERT INSERT INSERT INSERT",
    "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_fields": "INSERT INSERT INSERT INSERT",
    "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_fields_pk": "INSERT INSERT",
    "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_fields_update_fields_db_column": "INSERT INSERT",
    "bulk_create.tests.BulkCreateTests.test_update_conflicts_unique_two_fields_unique_fields_both": "INSERT INSERT",
    "custom_managers.tests.CustomManagerTests.test_abstract_model_with_custom_manager_name": "INSERT",
    "delete.tests.DeletionTests.test_queryset_delete_returns_num_rows": "DELETE DELETE",
    "bulk_create.tests.BulkCreateTests.test_simple": "INSERT",
    "bulk_create.tests.BulkCreateTests.test_long_non_ascii_text": "INSERT",
    "bulk_create.tests.BulkCreateTests.test_long_and_short_text": "INSERT",
    # Four objects, with batch sizes 1, 2, 3, and 4, clearing the table between calls.
    "bulk_create.tests.BulkCreateTests.test_explicit_batch_size": (
        "INSERT INSERT INSERT INSERT DELETE INSERT INSERT DELETE INSERT INSERT DELETE INSERT"
    ),
    "delete.tests.FastDeleteTests.test_fast_delete_instance_set_pk_none": "DELETE",
    "delete_regress.tests.DeleteTests.test_meta_ordered_delete": "DELETE",
    "get_or_create.tests.GetOrCreateTests.test_get_or_create_redundant_instance": "INSERT",
    "get_or_create.tests.UpdateOrCreateTests.test_create_twice": "INSERT UPDATE",
    "queries.test_bulk_update.BulkUpdateNoteTests.test_set_mixed_fields_to_null": "UPDATE",
    "queries.test_bulk_update.BulkUpdateNoteTests.test_functions": "UPDATE UPDATE",
    "queries.test_bulk_update.BulkUpdateTests.test_updated_rows_when_passing_duplicates": "UPDATE UPDATE UPDATE",
    "update.tests.AdvancedTests.test_update": "UPDATE",
    "update.tests.AdvancedTests.test_update_multiple_objects": "UPDATE",
    "update.tests.AdvancedTests.test_update_fk": "UPDATE",
    "update.tests.AdvancedTests.test_update_multiple_fields": "UPDATE",
}
if ADDITIONAL:
    READS = {}
    WRITE_SQL = {}
if MODELS:
    WRITE_SQL = {
        "async.test_async_auth.AsyncAuthTest.test_aauthenticate": "UPDATE",
        "async.test_async_auth.AsyncAuthTest.test_alogin_new_user": "DELETE UPDATE INSERT DELETE UPDATE",
        "async.test_async_auth.AsyncAuthTest.test_alogout": "DELETE UPDATE DELETE",
    }
WRITE_SQL.update({name: " ".join(["INSERT"] * count) for name, count in ATOMIC_TESTS.items()})
if EXTENDED:
    WRITE_SQL.update(
        {
            "field_defaults.tests.DefaultTests.test_field_defaults": "INSERT",
            "update.tests.SimpleTest.test_empty_update": "UPDATE",
        }
    )


# Whole sync bodies retain Django's own transactions, query-count
# instrumentation and server cursors. Check the driver independently
# from the exact call sequences exercised by the async method adapters.
REQUIRED_READS = set(SYNC_TESTS)
if COMPILER and not NATIVE:
    REQUIRED_READS = (
        {
            "queries.tests.Queries1Tests.test_ticket1050",
            "queries.test_qs_combinators.QuerySetSetOperationTests.test_count_union",
            "bulk_create.tests.BulkCreateTests.test_simple",
            "update.tests.AdvancedTests.test_update_multiple_fields",
        }
        if not ADDITIONAL
        else set(SYNC_TESTS)
    )
    WRITE_SQL = {name: verbs for name, verbs in WRITE_SQL.items() if name.startswith("async.") or name in ATOMIC_TESTS}
    if not ADDITIONAL:
        WRITE_SQL["update.tests.AdvancedTests.test_update_multiple_fields"] = "UPDATE"
        WRITE_SQL["custom_managers.tests.CustomManagerTests.test_abstract_model_with_custom_manager_name"] = "INSERT"


if POSTGRES:
    WRITE_SQL["postgres_tests.test_functions.TestRandomUUID.test_random_uuid"] = "INSERT INSERT UPDATE"


if NATIVE:
    # Each number counts SELECTs that must use the native compiler and driver.
    # Zero requires the resolved query compiler unless all plans are empty.
    # None requires an error before SQL.
    native_cases = {
        "async.test_async_queryset.AsyncQuerySetTest": {
            "async_iteration": 1,
            "aiterator": 1,
            "aiterator_invalid_chunk_size": None,
            "aiterator_prefetch_related": 2,
            "acount": 1,
            "acount_cached_result": 1,
            "aaggregate": 1,
            "ain_bulk": 3,
            "aget": 1,
            "aexists": 2,
            "acontains": 2,
            "afirst": 2,
            "alast": 2,
            "aearliest": 2,
            "alatest": 2,
            "acreate": 1,
            # With writes on the loop, both the write-routed lookup
            # and the subsequent count() now start from a native plan.
            "aget_or_create": 2 if WRITES else 1,
            "aupdate_or_create": 2,
            "aupdate": 1,
            "adelete": 1,
            "abulk_update": 2,
        },
        "async.test_async_model_methods.AsyncModelOperationTest": {"asave": 1, "adelete": 1},
        # Each shortcut also reads through a related manager.
        "async.test_async_shortcuts.GetListObjectOr404Test": {"aget_object_or_404": 4, "get_list_or_404": 4},
        "or_lookups.tests.OrLookupsTests": {
            "filter_or": 4,
            "stages": 2,
            "complex_filter": 2,
            "pk_q": 2,
            "pk_in": 3,
            "q_negated": 3,
            "q_and": 3,
            "q_exclude": 1,
            "empty_in": 1,
        },
        "xor_lookups.tests.XorLookupsTests": {
            "filter": 2,
            "filter_multiple": 2,
            "filter_negated": 4,
            "exclude": 1,
            "stages": 2,
            "pk_q": 1,
            "empty_in": 1,
        },
        "custom_columns.tests.CustomColumnsTests": {
            "query_all_available_authors": 1,
            "author_querying": 1,
            "filter_first_name": 1,
            "field_error": None,
        },
        "custom_pk.tests.BasicCustomPKTests": {"querysets": 6, "querysets_relational": 5},
        "one_to_one.tests.OneToOneTests": {"manager_all": 2},
        "many_to_many.tests.ManyToManyTests": {"reverse_selects": 10},
        "queries.tests.Queries1Tests": {
            "negate_field": 2,
            "tickets_4088_4306": 5,  # A local ForeignKey value, then four related lookups.
            "ticket6074": 0,  # Both IN conditions have no values.
            "ticket6154": 2,  # Nested Q objects across joins.
            "ticket9985": 2,  # Repeated projections, then a subquery.
        },
        # The first float lookup warms the connection via the resolved
        # renderer. Subsequent reads reuse Django's prepared integer bounds.
        "queries.tests.Queries2Tests": {"ticket4289": 7, "ticket12239": 16},
        "queries.tests.Queries5Tests": {"ticket5261": 5},  # Combinations of empty Q objects.
        "queries.tests.NullInExcludeTest": {"null_in_exclude_qs": 4},
        "queries.tests.ValuesQuerysetTests": {"flat_values_list": 1, "named_values_list_flat": None},
        "queries.test_qs_combinators.QuerySetSetOperationTests": {"simple_union": 1},
        "queryset_pickle.tests.PickleabilityTestCase": {
            "datetime_callable_default_all": 1,
            "datetime_callable_default_filter": 1,
            "string_as_default": 1,
            "specialized_queryset": 3,  # A projection, dates() and a join.
            "filter_reverse_fk": 1,
        },
        "test_utils.tests.AssertQuerySetEqualTests": {"empty": 1, "ordered": 1, "flat_values_list": 1},
        "queries.tests.QuerySetSupportsPythonIdioms": {
            "slicing_can_slice_again_after_slicing": 6,  # One slice has a zero limit.
            "slicing_cannot_filter_queryset_once_sliced": None,
            "slicing_cannot_reorder_queryset_once_sliced": None,
            "slicing_cannot_combine_queries_once_sliced": None,
            "slicing_negative_indexing_not_supported_for_single_element": None,
            "slicing_negative_indexing_not_supported_for_range": None,
        },
        "lookup.tests.LookupTests": {
            "isnull_textfield": 2,
            "in": 1,
            "in_empty_list": 0,
            "lookup_int_as_str": 1,
            "lookup_date_as_str": 1,
            "chain_date_time_lookups": 4,
            "exact_sliced_queryset_limit_one": 1,
        },
        # Season has a custom text field. Only the integer columns participate
        # in these comparisons. Each assertion evaluates one projection.
        "lookup.tests.LookupQueryingTests": {
            "annotate": 1,
            "annotate_value_greater_than_value": 1,
            "annotate_field_greater_than_field": 1,
            "annotate_field_greater_than_value": 1,
            "annotate_field_greater_than_literal": 1,
            "annotate_literal_greater_than_field": 1,
            "annotate_less_than_float": 1,
            "annotate_greater_than_or_equal": 1,
            "annotate_greater_than_or_equal_float": 1,
        },
        "lookup.test_timefield.TimeFieldLookupTests": {"hour_lookups": 1},
    }
    projections = native_cases["lookup.tests.LookupTests"]
    if django.VERSION >= (6, 1):
        # Earlier releases mark this test as an expected failure.
        native_cases["queries.tests.NullInExcludeTest"]["col_not_in_list_containing_null"] = 1
        projections.update(
            values_single_field=1,
            values_two_fields=1,
            values_filter_and_single_field=1,
            values_filter_and_no_fields=1,
            values_no_field_names=1,
            values_relations=3,
            values_list_single_field=1,
            values_list_single_field_order_by=1,
            values_list_flat_order_by=1,
            values_list_flat_no_fields=1,
            values_list_relations=1,
            values_list_filter_and_no_fields=1,
            values_list_flat_more_than_one_field=None,
        )
    else:
        # These releases combine projections, joins, extra() and iteration.
        # Django 6.0 adds a filtered projection to each method and a flat list.
        projections.update(
            values=8 if django.VERSION >= (6, 0) else 7, values_list=6 if django.VERSION >= (6, 0) else 4
        )
    NATIVE_READS = {f"{cls}.test_{name}": n for cls, methods in native_cases.items() for name, n in methods.items()}
    NATIVE_EMPTY = {
        "or_lookups.tests.OrLookupsTests.test_empty_in": 1,
        "test_in_empty_list": 1,
        "test_ticket6074": 2,
        "test_slicing_can_slice_again_after_slicing": 1,
    }
    # The model delete test checks acount(). The QuerySet delete test fetches rows.
    NATIVE_SCALARS = {
        "annotations.tests.NonAggregateAnnotationTestCase.test_annotate_exists",
        "aggregation.tests.AggregateTestCase.test_count_star",
        "delete.tests.FastDeleteTests.test_fast_delete_qs",
        "async.test_async_model_methods.AsyncModelOperationTest.test_adelete",
        *(
            f"async.test_async_queryset.AsyncQuerySetTest.test_{name}"
            for name in (
                "aaggregate",
                "acount",
                "acreate",
                "aupdate_or_create",
                "aexists",
                "acontains",
            )
        ),
    }
    native_sync_cases = {
        "many_to_many.tests.ManyToManyTests": {"selects": 12},
        "many_to_one.tests.ManyToOneTests": {
            "selects": 13 if django.VERSION >= (6, 1) else 14,
            "reverse_selects": 19,
        },
        # These tests also fetch the related objects used by __str__().
        # Django 6.1 starts those fetches from a concrete Query. Its
        # filtered children must use the same builder as older releases.
        "one_to_one.tests.OneToOneTests": {"manager_get": 30},
        "m2m_through.tests.M2mThroughTests": {
            "get_on_intermediate_model": 3,
            "filter_on_intermediate_model": 5,
            "query_model_by_attribute_name_of_related_model": 1,
            "query_first_model_by_intermediate_model_attribute": 1,
            "query_second_model_by_intermediate_model_attribute": 1,
            "query_model_by_related_model_name": 1,
            "query_model_by_custom_related_name": 1,
        },
        "select_related.tests.SelectRelatedTests": {
            "access_fks_with_select_related": 1,
            "list_with_select_related": 1,
            "certain_fields": 1,
            "field_traversal": 1,
        },
        "select_related_onetoone.tests.ReverseSelectRelatedTestCase": {
            "basic": 1,
            "follow_next_level": 1,
            "follow_two": 1,
            "follow_two_next_level": 1,
            "forward_and_back": 1,
            "back_and_forward": 1,
            "nullable_relation": 1,
            "missing_reverse": 1,
            "nullable_missing_reverse": 1,
            "self_relation": 1,
        },
        "annotations.tests.NonAggregateAnnotationTestCase": {
            "basic_annotation": 1,
            "basic_f_annotation": 1,
            "filter_annotation": 1,
            "filter_annotation_with_f": 1,
            "annotation_reverse_m2m": 1,
            "joined_annotation": 1,
            "values_with_pk_annotation": 1,
            "annotate_with_aggregation": 1,
            "combined_annotation_commutative": 4,
            "values_annotation": 3,
            "values_fields_annotations_order": 1,
            "order_by_annotation": 1,
            "order_by_aggregate": 1,
            "annotate_exists": 1,
        },
        "annotations.tests.AliasTests": {
            "basic_alias": 1,
            "basic_alias_annotation": 2,
            "basic_alias_f_annotation": 2,
            "order_by_alias": 2,
            "order_by_alias_aggregate": 2,
            "alias_default_alias_expression": 2,
        },
        "aggregation.tests.AggregateTestCase": {
            "count_star": 1,
            "annotate_m2m": 2,
            "backwards_m2m_annotate": 2,
            "annotate_ordering": 2,
            "non_grouped_annotation_not_in_group_by": 1,
            "grouped_annotation_in_group_by": 1,
            "having_with_no_group_by": 1,
        },
        "aggregation_regress.tests.AggregationTests": {"annotate_values_list_flat": 1},
    }
    if WRITES:
        native_sync_cases.update(
            {
                "update.tests.AdvancedTests": {
                    "update": 1,
                    "update_multiple_objects": 1,
                    "update_multiple_fields": 1,
                    "update_all": 1,
                },
                "expressions.tests.ExpressionsNumericTests": {"increment_value": 1, "complex_expressions": 2},
                "expressions.tests.ExpressionOperatorTests": {
                    "lefthand_addition": 2,
                    "lefthand_subtraction": 2,
                    "lefthand_multiplication": 2,
                    "lefthand_division": 2,
                    "lefthand_modulo": 1,
                    "lefthand_power": 2,
                    "right_hand_addition": 2,
                    "right_hand_subtraction": 2,
                    "right_hand_multiplication": 2,
                    "right_hand_division": 2,
                    "right_hand_modulo": 1,
                    "righthand_power": 2,
                },
                "queries.test_bulk_update.BulkUpdateNoteTests": {
                    "simple": 1,
                    "multiple_fields": 2,
                    "set_mixed_fields_to_null": 2,
                },
                "queries.test_bulk_update.BulkUpdateTests": {"updated_rows_when_passing_duplicates": 0},
                "bulk_create.tests.BulkCreateTests": {
                    "simple": 2,
                    "long_non_ascii_text": 1,
                    "long_and_short_text": 1,
                    "explicit_batch_size": 4,
                    "large_batch_mixed": 3,
                    "ignore_conflicts_ignore": 3,
                    "update_conflicts_unique_fields": 5,
                    "update_conflicts_unique_fields_pk": 4,
                    "update_conflicts_unique_fields_update_fields_db_column": 3,
                    "update_conflicts_unique_two_fields_unique_fields_both": 3,
                },
                "delete.tests.FastDeleteTests": {
                    "fast_delete_all": 0,
                    "fast_delete_qs": 2,
                    "fast_delete_instance_set_pk_none": 0,
                },
            }
        )
        if django.VERSION >= (6, 0):
            # Django 5.2 forces DEBUG in this case. Server-side binding then
            # requires Django's query logging, so the driver cannot run it.
            native_sync_cases["bulk_create.tests.BulkCreateTests"]["large_batch_mixed_efficiency"] = 0

    # These sync methods also call get(), first(), list() and writes. Keep
    # their order and query-count assertions by dispatching one call at a time.
    NATIVE_SYNC = {f"{cls}.test_{name}": n for cls, methods in native_sync_cases.items() for name, n in methods.items()}
    NATIVE_READS.update(NATIVE_SYNC)
    NATIVE_ANNOTATIONS = {
        name
        for name in NATIVE_SYNC
        if name.startswith(("annotations.", "aggregation.", "aggregation_regress."))
        and not name.endswith(".test_count_star")
    }
    NATIVE_ANNOTATIONS.update(name for name in NATIVE_READS if name.startswith("lookup.tests.LookupQueryingTests."))
    # Bulk tests mix scalar count() with projected and model rows.
    NATIVE_ROW_BATCHES = {
        "bulk_create.tests.BulkCreateTests.test_" + name: rows
        for name, rows in {
            "simple": 1,
            "long_non_ascii_text": 0,
            "long_and_short_text": 0,
            "explicit_batch_size": 0,
            "large_batch_mixed": 0,
            "ignore_conflicts_ignore": 0,
            "update_conflicts_unique_fields": 2,
            "update_conflicts_unique_fields_pk": 3,
            "update_conflicts_unique_fields_update_fields_db_column": 1,
            "update_conflicts_unique_two_fields_unique_fields_both": 1,
        }.items()
    }
    NATIVE_ROW_BATCHES.update(dict.fromkeys(NATIVE_SCALARS, 0))
    # These tests mix native row batches with scalar counts or replay.
    NATIVE_ROW_BATCHES.update(
        {
            "async.test_async_queryset.AsyncQuerySetTest.test_aget_or_create": 1 if WRITES else 0,
            "many_to_many.tests.ManyToManyTests.test_selects": 10,
            "many_to_one.tests.ManyToOneTests.test_reverse_selects": 17,
            # The rows of dates() contain an annotation, which counts twice.
            "queryset_pickle.tests.PickleabilityTestCase.test_specialized_queryset": 4,
        }
    )
    NATIVE_WRITE_ONLY = {
        "bulk_create.tests.BulkCreateTests.test_large_batch_mixed_efficiency",
        "delete.tests.FastDeleteTests.test_fast_delete_all",
        "delete.tests.FastDeleteTests.test_fast_delete_instance_set_pk_none",
        "queries.test_bulk_update.BulkUpdateTests.test_updated_rows_when_passing_duplicates",
    }
    WRITE_SQL.update(
        {
            "async.test_async_queryset.AsyncQuerySetTest.test_acount_cached_result": "INSERT",
            "bulk_create.tests.BulkCreateTests.test_large_batch_mixed_efficiency": "INSERT INSERT",
            "delete.tests.FastDeleteTests.test_fast_delete_all": "DELETE",
            "delete.tests.FastDeleteTests.test_fast_delete_qs": "DELETE",
            "queries.test_bulk_update.BulkUpdateNoteTests.test_simple": "UPDATE",
            "queries.test_bulk_update.BulkUpdateNoteTests.test_multiple_fields": "UPDATE",
            "update.tests.AdvancedTests.test_update_all": "UPDATE",
            **{name: "UPDATE" for name in NATIVE_SYNC if name.startswith("expressions.")},
        }
    )
    SUITES = list(NATIVE_READS)

if TRANSACTIONS:
    SUITES = ["transactions", "transaction_hooks"]

if CONNECTIONS:
    SUITES = ["backends.postgresql.test_server_side_cursors", "serializers.test_data", "serializers.test_natural"]

APPS = sorted({suite.split(".")[0] for suite in SUITES})


# Verify the full sdist of each older release before collecting its tests.
PINNED_SDISTS = {
    "5.2.20": "37a2895b4039ad388ffc8fb62603aba497b0c2fe884eb40ead3e8ad7a3ccad57",
    "6.0.11": "54959d52de552eca94266c7d1ca5eff780245457432b0e8c4b26d43637bbc04e",
}


def upstream_tests(directory, *, full=False):
    lock = tomllib.loads((Path(__file__).resolve().parents[1] / "uv.lock").read_text())
    package = next(p for p in lock["package"] if p["name"] == "django")
    version = django.get_version()
    pinned_suites = (NATIVE, TRANSACTIONS, POSTGRES, EXTENDED, MODELS, EXTRA, CONNECTIONS, CONTRIB)
    compare_releases = full or any(pinned_suites)
    if version == package["version"]:
        url, digest = package["sdist"]["url"], package["sdist"]["hash"]
    elif compare_releases and version in PINNED_SDISTS:
        url = f"https://files.pythonhosted.org/packages/source/d/django/django-{version}.tar.gz"
        digest = "sha256:" + PINNED_SDISTS[version]
    else:
        versions = [package["version"], *PINNED_SDISTS] if compare_releases else [package["version"]]
        raise RuntimeError(f"Install Django {' or '.join(versions)} to match the upstream tests")
    with urllib.request.urlopen(url, timeout=60) as response:
        data = response.read()
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        raise RuntimeError("Django source distribution failed verification")
    root = f"django-{version}/tests"
    # The full suite reads files in docs/_ext and django/ alongside tests/.
    prefixes = (f"django-{version}/",) if full else tuple(f"{root}/{app}/" for app in APPS)
    if CONTRIB:
        prefixes += tuple(f"{root}/{app}/" for app in contrib.SUPPORT_APPS)
    if POSTGRES:
        # Widget and migration tests import helpers from these apps.
        prefixes += tuple(f"{root}/{app}/" for app in ("forms_tests", "migrations", "user_commands"))
    if EXTENDED:
        # select_for_update imports TestRouter without installing its test app.
        prefixes += (f"{root}/multiple_database/",)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        members = [m for m in archive if m.name.startswith(prefixes) and (full or m.isfile())]
        archive.extractall(directory, members=members, filter="data")
    return Path(directory) / root


@contextmanager
def worker_connections():
    """Release the sync connections used by one dispatch after its workers return."""
    opened = []

    def track(sender, connection, **kwargs):
        # The loop pool owns its detached wrappers and closes them itself.
        if connection in connections.all(initialized_only=True):
            opened.append(connection)

    connection_created.connect(track)
    try:
        yield
    finally:
        connection_created.disconnect(track)
        # A second sync_to_async call can land on a different ORM thread.
        # Close the actual wrappers from the synchronous test runner.
        for db in opened:
            if db.connection is not None:
                db.inc_thread_sharing()
                try:
                    db.close()
                finally:
                    db.dec_thread_sharing()


@contextmanager
def operation_runner(case, operation):
    """Run every dispatch in this test on the same loop, then release its pools."""
    if STANDALONE:
        with asyncio.Runner() as runner:

            @worker_connections()
            def submit():
                return runner.run(operation())

            yield submit
        return

    from django_bolt import BoltAPI  # noqa: PLC0415
    from django_bolt.testing import TestClient  # noqa: PLC0415

    api = BoltAPI()

    @api.get("/parity")
    async def parity() -> dict:
        await operation()
        return {"completed": True}

    with TestClient(api, share_db_connection=False) as client:

        @worker_connections()
        def submit():
            response = client.get("/parity")
            case.assertEqual(response.status_code, 200, response.text)
            case.assertEqual(response.json(), {"completed": True})

        yield submit


def feature_overrides(case):
    # Some upstream tests emulate other database capabilities in setUp().
    # Copy only overrides of boolean flags, never a connection or a cursor.
    overrides = {}
    for alias in case.databases:
        features = connections[alias].features
        flags = {
            name: value
            for name, value in vars(features).items()
            if type(value) is bool and type(getattr(type(features), name, None)) is bool
        }
        if flags:
            overrides[alias] = flags
    return overrides


def sync_operations(case, method, *, native=None):
    """Dispatch one ORM call at a time from an upstream synchronous test.

    Only the test body uses the bridge. Restore the original methods while
    the operation runs so that Bolt sees an ordinary, unmodified QuerySet.
    """
    from django_bolt import async_orm  # noqa: PLC0415

    originals = {name: getattr(QuerySet, name) for name in ("_fetch_all", "aggregate", "count", "exists", "in_bulk")}
    bridge_writes = case.id().startswith(("bulk_create.", "queries.test_bulk_update.", "update."))
    if bridge_writes:
        originals.update({name: getattr(QuerySet, name) for name in ("bulk_create", "bulk_update", "update")})
    if case.id().startswith("get_or_create.") and case.id() in WRITE_SQL:
        originals.update(get_or_create=QuerySet.get_or_create, update_or_create=QuerySet.update_or_create)
    if case.id().startswith(("bulk_create.", "delete_regress.")) and case.id() in WRITE_SQL:
        originals["delete"] = QuerySet.delete
    if case.id() == "delete.tests.DeletionTests.test_queryset_delete_returns_num_rows":
        originals["delete"] = QuerySet.delete
    if case.id() == "custom_managers.tests.CustomManagerTests.test_abstract_model_with_custom_manager_name":
        originals["create"] = QuerySet.create
    if case.id() in {"lookup.tests.LookupTests.test_iterator", "lookup.tests.LookupTests.test_values_iterator"}:
        originals["iterator"] = QuerySet.iterator
    manager_query = BaseManager.get_queryset
    model_method = "delete" if case.id().startswith("delete.") else "save"
    original = getattr(Model, model_method)
    result = None
    operation = None
    active_timezone = None
    error = None
    overrides = {}

    async def read():
        nonlocal result, error
        error = None
        try:
            with ExitStack() as stack:
                if native is not None:
                    stack.enter_context(native())
                if active_timezone is not None:
                    stack.enter_context(timezone.override(active_timezone))
                for alias, flags in overrides.items():
                    stack.enter_context(patch.multiple(connections[alias].features, **flags))
                result = await operation
        except Exception as exc:
            error = exc

    # CaptureQueriesContext observes the test thread's log. Capture actual
    # loop executions and let Django format their values on that thread.
    capture_queries = native is not None or case.id() in SYNC_TESTS or case.id().startswith(PREFETCH_CASE + ".")
    statements = []
    execute = async_orm._Statement.execute

    @wraps(execute)
    def trace(statement, sql, params=None):
        execute(statement, sql, params)
        statements.append((statement, sql, params))

    @contextmanager
    def queryset_methods(methods):
        # "create" is a reserved keyword argument of patch.multiple().
        with ExitStack() as stack:
            if native is not None:
                fn = manager_query if methods is originals else build(manager_query)
                stack.enter_context(patch.object(BaseManager, "get_queryset", fn))
            for name, fn in methods.items():
                stack.enter_context(patch.object(QuerySet, name, fn))
            yield

    def dispatch(coro):
        nonlocal operation, active_timezone, overrides
        operation = coro
        # A TestClient request starts in a new context. Mirror the calling
        # test's timezone when Django compiles timezone-sensitive expressions.
        if settings.USE_TZ:
            active_timezone = timezone.get_current_timezone()
        overrides = feature_overrides(case)
        with queryset_methods(originals), patch.object(Model, model_method, original):
            if capture_queries:
                statements.clear()
                with patch.object(async_orm._Statement, "execute", trace):
                    submit()
                for statement, sql, params in statements:
                    db = connections[statement.link.pool.alias]
                    if db.force_debug_cursor:
                        rendered = db.ops.last_executed_query(statement, sql, params)
                        db.queries_log.append({"sql": rendered})
                statements.clear()
            else:
                submit()
        if error is not None:
            raise error
        return result

    def local(qs):
        # Asking qs.db here would invoke a custom router twice.
        aliases = (qs._db,) if qs._db else case.databases
        return any(
            db.in_atomic_block or (db.queries_logged and not capture_queries) or db.execute_wrappers
            for db in (connections[alias] for alias in aliases)
        )

    def fetch(qs):
        if local(qs) or qs._result_cache is not None:
            return originals["_fetch_all"](qs)
        dispatch(evaluate(qs))

    async def evaluate(qs):
        if native is not None and COMPILER:
            await sync_to_async(list)(qs)
            return
        async for _ in qs:
            pass

    def iterate(qs, *args, **kwargs):
        async def collect():
            return [item async for item in qs.aiterator(*args, **kwargs)]

        yield from dispatch(collect())

    def bridge(name):
        def call(qs, *args, **kwargs):
            if local(qs) or qs._for_write:
                return originals[name](qs, *args, **kwargs)
            if name == "iterator":
                return iterate(qs, *args, **kwargs)
            return dispatch(getattr(qs, "a" + name)(*args, **kwargs))

        return call

    def model_on_worker(obj, *args, **kwargs):
        db = connections[kwargs.get("using") or "default"]
        if getattr(type(obj), model_method) is not model_on_worker or db.in_atomic_block:
            return original(obj, *args, **kwargs)
        return dispatch(getattr(obj, "a" + model_method)(*args, **kwargs))

    def build(fn):
        async def invoke(args, kwargs):
            return fn(*args, **kwargs)

        def call(*args, **kwargs):
            return dispatch(invoke(args, kwargs))

        return call

    with operation_runner(case, read) as submit, ExitStack() as stack:
        builders = ()
        if native is not None:
            # Capture these after the worker has installed its QuerySet hooks.
            # Restore them on the loop, including during initial construction.
            builders = (
                "all",
                "filter",
                "exclude",
                "annotate",
                "alias",
                "select_related",
                "order_by",
                "distinct",
                "reverse",
                "union",
                "intersection",
                "difference",
                "values",
                "values_list",
                "__getitem__",
            )
            originals.update({name: getattr(QuerySet, name) for name in (*builders, "get", "first")})
            if WRITES and case.id().startswith("expressions."):
                originals["update"] = QuerySet.update
            if WRITES and case.id().startswith("delete."):
                originals["delete"] = QuerySet.delete
        methods = {name: build(fn) if name in builders else bridge(name) for name, fn in originals.items()}
        methods["_fetch_all"] = fetch
        stack.enter_context(queryset_methods(methods))
        if case.id().startswith(("force_insert_update.", "field_defaults.", "update_only_fields.", "delete.")):
            stack.enter_context(patch.object(Model, model_method, model_on_worker))
        method()


async def transaction_operations(method):
    """Run an upstream sync transaction test on one long-lived worker task.

    Keep the original test body and final Django reads on an independent
    thread. Send block entry, ORM writes, hook registration and block exit to
    the same task so every nested savepoint belongs to the same connection.
    """
    from django_bolt import async_orm  # noqa: PLC0415

    loop = asyncio.get_running_loop()
    operations = asyncio.Queue()

    def dispatch(operation):
        result = Future()
        loop.call_soon_threadsafe(operations.put_nowait, (operation, result))
        return result.result(timeout=60)

    @contextmanager
    def atomic():
        scope = async_orm.atomic()
        dispatch(scope.__aenter__())
        try:
            yield
        except BaseException:
            if not dispatch(scope.__aexit__(*sys.exc_info())):
                raise
        else:
            dispatch(scope.__aexit__(None, None, None))

    def run_test():
        module = sys.modules[method.__module__]
        manager = module.Thing.objects if module.__name__.startswith("transaction_hooks.") else module.Reporter.objects
        tx = SimpleNamespace(atomic=atomic, on_commit=lambda fn, **kwargs: dispatch(async_orm.on_commit(fn, **kwargs)))

        def create(**kwargs):
            return dispatch(manager.acreate(**kwargs))

        try:
            # Only the test module and its own model's manager see these
            # adapters. Django's transaction functions stay unchanged.
            with patch.object(module, "transaction", tx), patch.object(manager, "create", create):
                method()
        finally:
            connections.close_all()
            loop.call_soon_threadsafe(operations.put_nowait, None)

    body = asyncio.create_task(asyncio.to_thread(run_test))
    while (item := await operations.get()) is not None:
        operation, result = item
        try:
            result.set_result(await operation)
        except BaseException as exc:
            result.set_exception(exc)
    await body


@contextmanager
def monitor_codes(event, codes, record):
    monitor = sys.monitoring
    tool = next(slot for slot in range(6) if monitor.get_tool(slot) is None)
    with ExitStack() as stack:
        monitor.use_tool_id(tool, "django-orm-parity")
        stack.callback(monitor.free_tool_id, tool)
        monitor.register_callback(tool, event, record)
        stack.callback(monitor.register_callback, tool, event, None)
        for code in codes:
            monitor.set_local_events(tool, code, event)
            stack.callback(monitor.set_local_events, tool, code, 0)
        yield


class NativeSQL:
    """Follow each SQL object from a successful compiler return to libpq."""

    writes = ("insert", "update", "bulk_update", "delete")
    # Exclude only the exact control commands issued by the loop driver.
    # A SQL verb allowlist can silently drop comments, newlines, and new SQL.
    control = re.compile(
        r"BEGIN|COMMIT|ROLLBACK|(?:ROLLBACK TO |RELEASE )?SAVEPOINT bolt_sp_[0-9]+"
        r'|(?:FETCH FORWARD [0-9]+ FROM|CLOSE) "_bolt_(?:curs|tx)_[0-9]+"'
    )

    def __init__(self):
        from django_bolt import _orm_native, _orm_native_writes, _orm_resolved, async_orm  # noqa: PLC0415

        self.declarations = {
            async_orm._Declare.execute.__code__: "WITH",
            async_orm._TransactionCursor.declare.__code__: "WITHOUT",
        }
        self.producers = {
            _orm_native.compile_select.__code__: "compiled",
            _orm_resolved.compile_statement.__code__: "resolved",
        }
        for action in self.writes:
            self.producers[getattr(_orm_native_writes, f"compile_{action}").__code__] = action
        self.codes = {
            **self.producers,
            inspect.unwrap(async_orm._Statement.execute).__code__: "submit",
            async_orm._Statement.wait.__code__: "complete",
            async_orm._deliver.__code__: "delivery",
        }
        self.stale = getattr(async_orm._Libpq, "STALE", None)
        self.readers = {async_orm._Pool.fetch.__code__, async_orm._Pool.declare.__code__}
        self.prepared = {}
        self.pending = {}
        self.retryable = {}
        self.stale_retries = 0

    def reset(self):
        self.prepared.clear()
        self.pending.clear()
        self.retryable.clear()

    def consume(self, sql):
        match = self.prepared.pop(id(sql), None)
        return match[1] if match and type(sql) is str else "unmatched"

    def reader(self, statement):
        # Only these two pool operations retry a read after queuing it.
        # A new operation, even with the same SQL object, has its own frame.
        caller = sys._getframe(1)
        while caller and caller.f_code not in self.readers:
            caller = caller.f_back
        return caller if caller and caller.f_locals.get("statement") is statement else None

    def declared_query(self, sql):
        # Server-side cursors wrap the SELECT before passing it through
        # the regular statement path. Verify both the envelope and
        # the original SQL object, without treating arbitrary DECLARE as control.
        caller = sys._getframe(1)
        while caller and caller.f_code not in self.declarations:
            caller = caller.f_back
        if caller:
            data = caller.f_locals
            query = data["sql"]
            hold = self.declarations[caller.f_code]
            if sql == f'DECLARE "{data["self"].name}" NO SCROLL CURSOR {hold} HOLD FOR {query}':
                return query
        return sql

    def record(self, code, result, frame):
        event = self.codes[code]
        if code in self.producers:
            if result is not None:
                if event == "resolved" and _get_running_loop() is None:
                    event = "extension" if frame.get("extensions") else "worker"
                for item in result if type(result) is list else (result,):
                    if item and (sql := item[0]):
                        # Strong references prevent id reuse across statements.
                        self.prepared[id(sql)] = sql, event
            return None
        if event == "delivery":
            # Rust reports STALE only for a queued statement PostgreSQL
            # never received. A server error or a lost response cannot
            # authorize another use of the SQL object.
            statement = frame["statement"]
            if self.stale is not None and frame["result"][0] == self.stale:
                sent = self.pending.pop(id(statement), None)
                if sent:
                    _, origin, sql, reader = sent
                    if reader is not None and not statement.abandoned and not statement.waiter.cancelled():
                        self.retryable[reader] = sql, origin
            return None
        statement = frame["self"]
        if event == "complete":
            if sent := self.pending.pop(id(statement), None):
                return sent[1]
            return None
        sql = frame["sql"]
        if type(sql) is str:
            if self.control.fullmatch(sql):
                return None
            if sql.startswith("DECLARE "):
                sql = self.declared_query(sql)
        reader = self.reader(statement)
        retry = self.retryable.pop(reader, None)
        if retry and retry[0] is sql:
            self.stale_retries += 1
            origin = retry[1]
        else:
            origin = self.consume(sql)
        self.pending[id(statement)] = statement, origin, sql, reader if origin != "unmatched" else None
        return origin


class StatementCoverage:
    """Trace ORM dispatches, optionally accounting for setup and teardown separately."""

    def __init__(self, *, include_fixtures=False):
        from django_bolt import _orm_intercept, _orm_writes, async_orm  # noqa: PLC0415

        # The full suite also exercises ORM operations outside test methods.
        # Keep separate producer records so a fixture cannot seed a test hit.
        self.fixtures = StatementCoverage() if include_fixtures else None
        self.trace = NativeSQL()
        self.test = None
        self.sent = Counter()
        self.completed = Counter()
        self.local = Counter()
        self.local_pending = {}
        self.local_completed = 0
        self.local_repeated_completed = 0
        self.local_rewritten_completed = 0
        self.independent = 0
        self.independent_cases = Counter()
        self.independent_compilations = Counter()
        self.misses = Counter()
        self.fallbacks = Counter()
        self.as_sql_callers = Counter()
        self.as_sql_sites = Counter()
        self.sql_by_test = defaultdict(Counter)
        self.compilers = {inspect.unwrap(getattr(compiler, name).as_sql).__code__ for name in compiler.__all__}
        self.compiler_steps = {
            inspect.unwrap(compiler.SQLCompiler.setup_query).__code__,
            inspect.unwrap(compiler.SQLCompiler.get_select).__code__,
            inspect.unwrap(compiler.SQLCompiler.compile).__code__,
        }
        self.executors = {
            inspect.unwrap(fn).__code__
            for name in compiler.__all__
            for method in ("execute_sql", "execute_returning_sql")
            if (fn := getattr(getattr(compiler, name), method, None)) is not None
        }
        self.bridge = _orm_intercept._Execution
        self.local_executors = {
            _orm_intercept._Cursor.execute.__code__,
            _orm_intercept._run.__code__,
            # A pre-send pool refusal can move a bound UPDATE to its owner's cursor.
            inspect.unwrap(_orm_writes._execute_bound_update).__code__,
        }
        # Instrumentation can install a shared *args wrapper on many methods.
        # Observe Django's real arguments and skip its decorators when finding
        # the caller. An unrelated decorated method must never count as SQL.
        self.cursor_execute = inspect.unwrap(CursorWrapper.execute).__code__
        self.cursor_inner = inspect.unwrap(CursorWrapper._execute).__code__
        self.driver = async_orm._Statement

    def case_id(self):
        if self.test is not None:
            return self.test.id()
        caller = sys._getframe(1)
        while caller:
            if caller.f_code.co_name in ("setUp", "setUpClass", "setUpTestData", "tearDown", "tearDownClass"):
                return f"{caller.f_globals['__name__']}.{caller.f_code.co_qualname}"
            caller = caller.f_back
        return "<outside test method>"

    def compiler_owner(self, code, caller):
        if caller.f_globals.get("__name__", "").startswith("django_bolt."):
            return caller
        # Count direct calls even when Bolt only requests empty-result
        # metadata or a cached template's WHERE clause. Django and application
        # expressions can legitimately compile their own operands.
        if code in self.compiler_steps:
            return None
        # A hook can embed query.sql_with_params() in a native statement.
        # Exclude str(query) inspection and independent executions.
        while caller:
            parent = caller.f_code
            if parent in self.trace.producers:
                return caller
            if parent is Query.__str__.__code__ or parent in self.executors or parent in self.compilers:
                break
            caller = caller.f_back
        return None

    @staticmethod
    def leading_arguments(frame):
        code, data = frame.f_code, frame.f_locals
        names = code.co_varnames
        args = tuple(data.get(name) for name in names[: min(code.co_argcount, 2)])
        if len(args) < 2 and code.co_flags & inspect.CO_VARARGS:
            extra = data.get(names[code.co_argcount + code.co_kwonlyargcount])
            if type(extra) is tuple:
                args += extra[:2]
        return args

    @classmethod
    def forwards_arguments(cls, frame, cursor, sql):
        data = frame.f_locals
        if data.get("self") is cursor and data.get("sql") is sql:
            return True
        args = cls.leading_arguments(frame)
        return len(args) >= 2 and args[0] is cursor and args[1] is sql

    def compiler_caller(self, frame):
        # A decorated compiler may raise EmptyResultSet without ever
        # reaching a cursor. Skip a wrapper only when it actually forwards
        # the same compiler. Separate inspection must stay independent.
        caller = frame.f_back
        instance = frame.f_locals.get("self")
        method = inspect.getattr_static(type(instance), frame.f_code.co_name, None)
        if type(method) is not FunctionType or method.__code__ is frame.f_code or "__wrapped__" not in vars(method):
            return caller
        parent = caller
        while parent and parent.f_back:
            code = parent.f_code
            if code is method.__code__:
                args = self.leading_arguments(parent)
                if args and args[0] is instance:
                    return parent.f_back
                break
            if code in self.compilers or code in self.executors or code in self.compiler_steps:
                break
            parent = parent.f_back
        return caller

    def cursor_forwarder(self, frame, cursor, sql):
        code = frame.f_code
        if code is self.cursor_execute or code in self.executors or code in self.local_executors:
            return False
        if frame.f_globals.get("__name__") == CursorWrapper.__module__:
            return True
        # Helpers needn't call their arguments self and sql. Require both
        # frames to forward the same objects, so a probe on another cursor
        # or a raw query with equal SQL cannot inherit the ORM submission.
        if (
            frame.f_back is not None
            and self.forwards_arguments(frame, cursor, sql)
            and self.forwards_arguments(frame.f_back, cursor, sql)
        ):
            return True
        # Check the current decorator chain. Instrumentation may be installed
        # after monitoring starts, and variadic wrappers have no self/sql locals.
        seen = set()
        for owner in type(cursor).__mro__:
            execute = vars(owner).get("execute")
            while type(execute) is FunctionType and execute.__code__ is not self.cursor_execute and execute not in seen:
                if code is execute.__code__:
                    return True
                seen.add(execute)
                execute = vars(execute).get("__wrapped__")
        return False

    def cursor(self, frame):
        # Count Django's cursor calls separately from actual loop sends.
        # A bridged compiler may keep a transaction, chunked cursor, or
        # execute wrapper on its own connection. A synchronous test or a
        # hook issuing an independent query has no such bridge.
        # Failed calls have no PY_RETURN event. Never reuse their pending
        # state if Python recycles a frame before the next test boundary.
        self.local_pending.pop(id(frame), None)
        cursor = frame.f_locals["self"]
        if isinstance(cursor.cursor, self.driver):
            return
        sql = frame.f_locals["sql"]
        caller = frame.f_back
        while caller and self.cursor_forwarder(caller, cursor, sql):
            caller = caller.f_back
        if not caller:
            return
        if caller.f_code in self.executors:
            if type(caller.f_locals["self"]) is not self.bridge:
                self.independent += 1
                self.independent_cases[self.case_id(), type(caller.f_locals["self"]).__name__] += 1
                return
        elif caller.f_code not in self.local_executors:
            return
        origin = self.trace.consume(sql)
        self.local[origin] += 1
        if self.test is not None:
            self.sql_by_test[self.test.id()]["local_submitted"] += 1
        if origin == "unmatched":
            self.misses[self.case_id()] += 1
        else:
            # Wrappers may replace SQL, block it, or issue their own raw
            # queries on this same cursor. Match the public execute() call,
            # without retaining a reference to its frame or the caller stack.
            self.local_pending[id(frame)] = SimpleNamespace(
                sql=sql, params=frame.f_locals["params"], cursor=cursor, completed=False, compiled={}
            )

    def local_call(self, frame):
        # Stop at the nearest execute(), even if it was a raw call. Walking
        # further could attribute its SQL to an enclosing ORM operation.
        while frame and frame.f_code is not self.cursor_execute:
            frame = frame.f_back
        return self.local_pending.get(id(frame)) if frame else None

    @staticmethod
    def forwarded_compiler(call, sql, params):
        if not call.compiled or sql is call.sql or not issubclass(type(sql), str):
            return None
        if compiled := call.compiled.get(id(sql)):
            return compiled[2]

        def executable(text):
            # Disregard SQL shown only in a comment and tags inserted between
            # tokens. Keep token boundaries, quoted identifiers and literals.
            parts = (
                value
                for kind, value in lexer.tokenize(text)
                if kind not in tokens.Comment and kind not in tokens.Whitespace
            )
            return "\0" + "\0".join(parts) + "\0"

        def copied(source):
            # A wrapper may repackage the bindings. Never call custom
            # equality or iteration hooks on a parameter or its container.
            if not all(type(v) is list or type(v) is tuple for v in (params, source)):
                return False
            return len(params) == len(source) and all(x is y for x, y in zip(params, source, strict=True))

        forwarded = executable(str.__str__(sql))
        original = executable(call.sql)
        for text, values, name in call.compiled.values():
            text = executable(text)
            if text not in forwarded:
                continue
            # An inspected query may also be a prefix of the original or
            # use identical SQL with different parameters.
            if (
                text == original
                and params is not call.params
                and (params is values or copied(values) and not copied(call.params))
            ):
                return name
            if text not in original or text in forwarded.replace(original, "\0", 1):
                return name
        return None

    def wrapper_sql(self, frame, *, completed):
        call = self.local_call(frame)
        if call is None or call.cursor is not frame.f_locals["self"]:
            return
        sql = frame.f_locals["sql"]
        if completed:
            if sql is not call.sql:
                self.local_rewritten_completed += 1
            elif call.completed:
                self.local_repeated_completed += 1
            else:
                call.completed = True
                self.local_completed += 1
        elif name := self.forwarded_compiler(call, sql, frame.f_locals["params"]):
            self.fallbacks[self.case_id(), "execute_wrapper", name] += 1

    def reset(self):
        self.test = None
        self.trace.reset()
        self.local_pending.clear()

    def start(self, code, offset):
        active = self if self.test is not None else self.fixtures
        if code is self.cursor_execute:
            if active is not None:
                active.cursor(sys._getframe(1))
            return
        if code is self.cursor_inner:
            if active is not None and active.local_pending:
                active.wrapper_sql(sys._getframe(1), completed=False)
            return
        if code in self.compilers or code in self.compiler_steps:
            if active is not None:
                caller = self.compiler_caller(sys._getframe(1))
                if code in self.compilers:
                    # Include direct calls in Django's own compiler tests.
                    # These are observable even if no statement is sent.
                    name = caller.f_globals.get("__name__", "<unknown>")
                    origin = f"{name}.{caller.f_code.co_qualname}"
                    active.as_sql_callers[origin] += 1
                    active.as_sql_sites[active.case_id(), origin, code.co_qualname] += 1
                    # An executor can return on EmptyResultSet before it opens
                    # a cursor. A cursor decorator can also obscure the caller.
                    # Keep these invocations separate from SQL submissions.
                    if caller.f_code in self.executors and type(caller.f_locals["self"]) is not self.bridge:
                        active.independent_compilations[active.case_id(), origin] += 1
                owner = self.compiler_owner(code, caller)
                if owner is not None:
                    active.fallbacks[active.case_id(), owner.f_globals["__name__"], owner.f_code.co_name] += 1
            return
        case = sys._getframe(1).f_locals["self"]
        if code is UnitTestCase._callTestMethod.__code__:
            if self.test is None:
                if self.fixtures is not None:
                    self.fixtures.reset()
                self.test = case
        elif self.test is case:
            # Also reached when the test raises instead of returning.
            self.reset()

    def finish(self, code, offset, result):
        active = self if self.test is not None else self.fixtures
        if active is None:
            return
        caller = sys._getframe(1)
        if code is self.cursor_execute:
            active.local_pending.pop(id(caller), None)
            return
        if code is self.cursor_inner:
            if active.local_pending:
                active.wrapper_sql(caller, completed=True)
            return
        if code in self.compilers:
            if active.local_pending and (call := active.local_call(caller)):
                for item in result if type(result) is list else (result,):
                    if type(item) is tuple and len(item) == 2 and type(sql := item[0]) is str and sql:
                        call.compiled[id(sql)] = sql, item[1], code.co_qualname
            return
        frame = caller.f_locals
        if code is UnitTestCase._callTestMethod.__code__:
            if self.test is frame["self"]:
                self.reset()
            return
        origin = active.trace.record(code, result, frame)
        if origin is None:
            return
        if _get_running_loop() is None:
            raise RuntimeError(f"Driver ran outside the loop in {active.case_id()}")
        if active.trace.codes[code] == "complete":
            active.completed[origin] += 1
        else:
            active.sent[origin] += 1
            if active.test is not None:
                active.sql_by_test[active.test.id()]["loop_submitted"] += 1
            if origin == "unmatched":
                active.misses[active.case_id()] += 1

    @contextmanager
    def monitor(self):
        # The Django runner is serial but a test body may cross several
        # threads. Observe the same execution paths for each scope.
        body = UnitTestCase._callTestMethod.__code__
        cleanup = UnitTestCase._callTearDown.__code__
        with (
            monitor_codes(
                sys.monitoring.events.PY_START,
                (body, cleanup, self.cursor_execute, self.cursor_inner, *self.compiler_steps, *self.compilers),
                self.start,
            ),
            monitor_codes(
                sys.monitoring.events.PY_RETURN,
                (*self.trace.codes, body, self.cursor_execute, self.cursor_inner, *self.compilers),
                self.finish,
            ),
        ):
            yield

    def check_routes(self, writes):
        done = self.completed
        direct = done.total() - sum(done[key] for key in ("resolved", "worker", "extension", "unmatched"))
        print(
            f"Rust SQL matched {done.total() - done['unmatched']}/{done.total()} completed Bolt statements "
            f"({direct} builder, {done['resolved']} resolved on loop, {done['worker']} resolved on worker, "
            f"{done['extension']} with worker hooks). "
            f"{self.sent.total()} submitted, of which {self.trace.stale_retries} followed a pre-send STALE. "
            f"{self.sent['unmatched']} unmatched. "
            f"Bolt called Django's SQL compiler {self.fallbacks.total()} times."
        )
        print(
            f"Rust SQL matched {self.local.total() - self.local['unmatched']}/{self.local.total()} "
            f"Bolt statements at Django cursor entry. {self.local_completed} completed with the original SQL, "
            f"with {self.local_repeated_completed} additional original SQL executions. "
            f"{self.local_rewritten_completed} completed with wrapper-rewritten SQL. "
            f"Observed {self.independent} independent Django ORM cursor calls and "
            f"{self.independent_compilations.total()} Django ORM executor compilations outside Bolt."
        )
        if self.as_sql_callers:
            print(
                f"Observed {self.as_sql_callers.total()} Django as_sql() calls from "
                f"{len(self.as_sql_callers)} callers, including explicit compiler inspection."
            )
        if self.misses:
            raise RuntimeError(f"Missing native SQL for Bolt statements in {self.misses.most_common(20)}")
        if self.fallbacks:
            raise RuntimeError(f"Bolt delegated SQL compilation to Django in {self.fallbacks.most_common(20)}")
        if writes and self.independent:
            raise RuntimeError(f"ORM statements bypassed interception in {self.independent_cases.most_common(20)}")
        if writes and self.independent_compilations:
            raise RuntimeError(
                f"ORM compilation bypassed interception in {self.independent_compilations.most_common(20)}"
            )

    def verify(self, *, owned=False, writes=None):
        if writes is None:
            writes = WRITES
        self.check_routes(writes)
        if self.fixtures is not None:
            print("Checking ORM dispatches outside test methods")
            self.fixtures.check_routes(writes)
        # A successful fixture cannot stand in for a test body.
        if self.completed.total() == self.completed["unmatched"] and not (owned and self.local_completed):
            location = "on the loop or a Django-owned connection" if owned else "on the loop"
            raise RuntimeError(f"No native statement completed {location}")


class CompilerCoverage:
    """Observe successful Rust compilations and Django calls separately."""

    def __init__(self):
        self.active = None
        self.on_loop = Counter()
        self.off_loop = Counter()
        self.native_on = Counter()
        self.native_off = Counter()

    def resolved(self, code, offset, result):
        if self.active is not None and result is not None:
            name, loop = self.active
            calls = self.native_on if _get_running_loop() is loop else self.native_off
            statement = sys._getframe(1).f_locals["compiler"]
            calls[name, type(statement)] += 1

    def record(self, code, offset):
        active = self.active
        if active is not None:
            name, loop = active
            calls = self.on_loop if _get_running_loop() is loop else self.off_loop
            calls[name, code] += 1

    @contextmanager
    def monitor(self):
        from django_bolt import _orm_resolved  # noqa: PLC0415 - stock run must not import Bolt

        codes = [inspect.unwrap(getattr(compiler, name).as_sql).__code__ for name in compiler.__all__]
        resolved = [_orm_resolved.compile_statement.__code__]
        with (
            monitor_codes(sys.monitoring.events.PY_START, codes, self.record),
            monitor_codes(sys.monitoring.events.PY_RETURN, resolved, self.resolved),
        ):
            yield

    async def run(self, name, body):
        # Cases run serially. Exclude fixtures, native async tests and transaction adapters.
        self.active = name, asyncio.get_running_loop()
        try:
            await sync_to_async(body)()
        finally:
            self.active = None

    def verify(self):
        # A subquery can call as_sql() again. A cache hit can skip it.
        for location, calls in (("on", self.on_loop), ("off", self.off_loop)):
            cases = len({name for name, _ in calls})
            print(f"Sync test bodies made {calls.total()} as_sql() calls {location} the caller loop in {cases} cases")
        for location, calls in (("on", self.native_on), ("off", self.native_off)):
            cases = len({name for name, _ in calls})
            print(f"Rust compiled {calls.total()} resolved statements {location} the caller loop in {cases} cases")
        if POSTGRES:
            for case in (
                "db_functions.text.test_sha256.SHA256Tests.test_transform",
                "postgres_tests.test_aggregates.TestAggregateDistinct.test_jsonb_agg_distinct_true",
                "postgres_tests.test_aggregates.TestStatisticsAggregate.test_corr_general",
                "postgres_tests.test_array.TestQuerying.test_isnull",
                "postgres_tests.test_array.TestQuerying.test_contains",
                "postgres_tests.test_array.TestQuerying.test_index",
                "postgres_tests.test_hstore.TestQuerying.test_has_key",
                "postgres_tests.test_hstore.TestQuerying.test_key_transform",
                "postgres_tests.test_trigram.TrigramTest.test_trigram_concat_precedence",
            ):
                self.require(case, compiler.SQLCompiler)
            self.require(
                "postgres_tests.test_functions.TestRandomUUID.test_random_uuid",
                compiler.SQLInsertCompiler,
                on_loop=WRITES,
            )
        elif MODELS:
            self.require("db_functions.text.test_chr.ChrTests.test_annotate", compiler.SQLCompiler)
            self.require(
                "model_fields.test_textfield.TextFieldTests.test_emoji", compiler.SQLInsertCompiler, on_loop=WRITES
            )
        elif CONTRIB:
            for case in contrib.SYNC_TESTS:
                self.require(case, compiler.SQLCompiler)
        elif EXTRA:
            self.require("get_object_or_404.tests.GetObjectOr404Tests.test_get_object_or_404", compiler.SQLCompiler)
        else:
            update = "update.tests.AdvancedTests.test_update_multiple_fields"
            insert = "custom_managers.tests.CustomManagerTests.test_abstract_model_with_custom_manager_name"
            if EXTENDED:
                self.require("ordering.tests.OrderingTests.test_default_ordering", compiler.SQLCompiler)
                self.require("ordering.tests.OrderingTests.test_extra_ordering", compiler.SQLCompiler)
                self.require("ordering.tests.OrderingTests.test_extra_ordering_with_table_name", compiler.SQLCompiler)
                self.require(
                    "nested_foreign_keys.tests.DeeplyNestedForeignKeysTests.test_inheritance", compiler.SQLCompiler
                )
                self.require(
                    "select_related_regress.tests.SelectRelatedRegressTests.test_regression_12851", compiler.SQLCompiler
                )
                self.require("lookup.tests.LookupQueryingTests.test_annotate", compiler.SQLCompiler)
                self.require(
                    "expressions_window.tests.WindowFunctionTests.test_row_range_rank_exclude_current_row",
                    compiler.SQLCompiler,
                )
            self.require("bulk_create.tests.BulkCreateTests.test_simple", compiler.SQLCompiler)
            self.require(update, compiler.SQLCompiler)
            self.require(update, compiler.SQLUpdateCompiler, on_loop=WRITES)
            self.require(insert, compiler.SQLInsertCompiler, on_loop=WRITES)

    def require(self, name, cls, *, on_loop=True):
        calls = self.on_loop if on_loop else self.off_loop
        native = self.native_on if on_loop else self.native_off
        if not calls[name, cls.as_sql.__code__] and not native[name, cls]:
            location = "on" if on_loop else "off"
            raise RuntimeError(f"Expected {cls.__name__} compilation {location} the caller loop in {name}")


async def native_assertions(case, method):
    """Build each QuerySet on the loop. Wait for its rows before the original assertion."""
    pending = []

    def defer(check, queryset, *args, **kwargs):
        pending.append((check, queryset, args, kwargs))

    with ExitStack() as stack:
        for name in ("assertQuerySetEqual", "assertSequenceEqual", "assertCountEqual"):
            stack.enter_context(patch.object(case, name, partial(defer, getattr(case, name))))
        if case.__module__ == "queryset_pickle.tests":
            # Pickle the same QuerySet, including its cache of rows from the loop.
            stack.enter_context(patch.object(case, "assert_pickles", partial(defer, case.assert_pickles)))
        if method.__name__ == "test_values":
            # Django 5.2 and 6.0 also call list(qs.iterator()) in this test.
            # Defer that one list() call, keeping the original iterator.
            stack.enter_context(patch.object(sys.modules[case.__module__], "list", lambda items: items, create=True))
        method()

    case.assertTrue(pending, "no upstream QuerySet assertions")
    for check, qs, args, kwargs in pending:
        if isinstance(qs, QuerySet):
            rows = await sync_to_async(list)(qs) if COMPILER else [item async for item in qs]
            # Keep the original QuerySet so Django can check its ordering.
            # The rows from iteration must also match its populated cache.
            case.assertSequenceEqual(qs, rows)
        else:
            qs = await sync_to_async(list)(qs)
        check(qs, *args, **kwargs)


@contextmanager
def native_coverage(calls, statements):
    """Count successful returns. A rejected plan or a failed read cannot satisfy the assertion."""
    from django_bolt import _orm_expressions, _orm_native, _orm_rows, async_orm  # noqa: PLC0415

    loop = asyncio.get_running_loop()
    trace = NativeSQL()
    codes = {
        **trace.codes,
        _orm_native._start.__code__: "plan",
        _orm_expressions.plan_for.__code__: "annotation",
        async_orm._Pool._execute_on.__code__: "execute",
        async_orm._native_select.__code__: "read",
        _orm_rows.native_rows.__code__: "rows",
        async_orm._Pool.fetch.__code__: "fetch",
        async_orm._Pool.fetch_cursor.__code__: "cursor",
        compiler.SQLCompiler.as_sql.__code__: "django",
    }

    def record(code, offset, result):
        event = codes[code]
        if event != "django" and _get_running_loop() is not loop:
            return
        # Empty plans and unchanged branches can share an immutable snapshot.
        # Count a constructed QuerySet only if it actually received that plan.
        if event == "plan" and type(sys._getframe(1).f_locals["query"]) is not _orm_native._Pending:
            return
        if event == "annotation" and result is None:
            return
        if code in trace.codes:
            origin = trace.record(code, result, sys._getframe(1).f_locals)
            if event == "complete" and origin:
                calls["completed"] += 1
                if origin in {"unmatched", "extension", "worker"}:
                    calls["unmatched"] += 1
                else:
                    calls["resolved_sql" if origin == "resolved" else "builder_sql"] += 1
                    if origin in trace.writes:
                        calls["native_writes"] += 1
                        calls[origin] += 1
            if event != "compiled":
                return
        if event == "execute":
            sql = sys._getframe(1).f_locals["sql"]
            verb = sql.partition(" ")[0].upper()
            if verb not in {"INSERT", "UPDATE", "DELETE"}:
                return
            statements.append(verb)
            calls["writes"] += 1
            return
        if event == "compiled":
            if result is None:
                return
            if not result[0]:
                event = "empty"
            else:
                for keyword in ("JOIN", "GROUP BY", "HAVING"):
                    if f" {keyword} " in result[0]:
                        calls[keyword] += 1
        if event == "read" and result is async_orm._MISSING:
            return
        calls[event] += 1

    with monitor_codes(sys.monitoring.events.PY_RETURN, codes, record):
        yield


def native_test(case, method, runner):
    @wraps(method)
    def run():
        calls = Counter()
        statements = []
        observe = partial(native_coverage, calls, statements)
        expected = NATIVE_READS[case.id()]

        async def parity():
            with observe():
                if inspect.iscoroutinefunction(method):
                    await method()
                elif expected is None:
                    method()
                else:
                    await native_assertions(case, method)

        if case.id() in NATIVE_SYNC:
            sync_operations(case, method, native=observe)
        else:
            with operation_runner(case, parity) as submit:
                submit()
        case.assertGreater(calls["plan"], 0, f"No native query construction. Observed {calls}")
        if expected is None:
            case.assertEqual(set(calls), {"plan"}, calls)
        else:
            # Empty plans need no SQL. Mixed tests can also materialize
            # a Django Query and use Rust's resolved-query renderer.
            case.assertEqual(calls["compiled"], expected, calls)
            empty = NATIVE_EMPTY.get(case.id(), NATIVE_EMPTY.get(method.__name__, 0))
            case.assertEqual(calls["empty"], empty, calls)
            if method.__name__ in {"test_aiterator", "test_aiterator_prefetch_related"}:
                # The first FETCH returns all three models. Prefetch adds
                # a separate read for the related rows.
                case.assertEqual(calls["cursor"], 1, calls)
                case.assertEqual(calls["read"], expected - 1, calls)
            else:
                case.assertEqual(calls["read"], expected + calls["empty"], calls)
                case.assertGreaterEqual(calls["fetch"], expected, calls)
            case.assertEqual(calls["rows"], NATIVE_ROW_BATCHES.get(case.id(), expected + empty), calls)
            if case.id() == "queries.tests.Queries2Tests.test_ticket12239":
                case.assertEqual(calls["completed"], 17, calls)
                case.assertEqual(calls["resolved_sql"], 1, calls)
            if case.id() in NATIVE_WRITE_ONLY or (not expected and empty):
                case.assertEqual(calls["fetch"], 0, calls)
                case.assertEqual(calls["django"], 0, calls)
            elif not expected:
                case.assertGreater(calls["resolved_sql"], 0, calls)
        if case.id() in NATIVE_ANNOTATIONS:
            case.assertGreater(calls["annotation"], 0, calls)
        if case.id().startswith(
            ("select_related.", "select_related_onetoone.", "m2m_through.tests.M2mThroughTests.test_query_")
        ) or method.__name__ in {
            "test_annotation_reverse_m2m",
            "test_joined_annotation",
            "test_values_with_pk_annotation",
            "test_alias_default_alias_expression",
            "test_annotate_m2m",
            "test_backwards_m2m_annotate",
            "test_annotate_ordering",
        }:
            case.assertEqual(calls["JOIN"], expected, calls)
        if method.__name__ in {
            "test_annotate_exists",
            "test_annotate_values_list_flat",
            "test_alias_default_alias_expression",
            "test_having_with_no_group_by",
        }:
            case.assertEqual(calls["HAVING"], expected, calls)

        # Count only successful write executions. A rejected plan, a retry,
        # or a different compiler cannot satisfy these expectations.
        writes = WRITE_SQL.get(case.id(), "").split() if WRITES else []
        case.assertEqual(statements, writes, calls)
        case.assertEqual(calls["unmatched"], 0, calls)
        case.assertEqual(calls["completed"], calls["builder_sql"] + calls["resolved_sql"], calls)
        case.assertGreaterEqual(calls["builder_sql"], (expected or 0) + len(writes), calls)
        for verb, count in Counter(writes).items():
            action = "bulk_update" if "bulk_update" in case.id() else verb.lower()
            case.assertEqual(calls[action], count, calls)
        runner.native.update(calls)
        runner.covered.add(case.id())

    return run


def bolt_test(case, method, runner):
    from django_bolt import async_orm  # noqa: PLC0415 - keep baseline free of Bolt imports

    @wraps(method)
    def run():
        reads = 0
        fetchall = async_orm._Statement.fetchall

        def record(statement):
            nonlocal reads
            rows = fetchall(statement)
            reads += 1
            return rows

        writes = []
        execute = async_orm._Pool._execute_on

        async def record_sql(pool, link, wrapper, sql, params, *, rows, **kwargs):
            nonlocal reads
            # Both the autocommit path and leased transaction sessions go
            # through this method. Ignore BEGIN, COMMIT, SAVEPOINT and SELECT.
            result = await execute(pool, link, wrapper, sql, params, rows=rows, **kwargs)
            verb = sql.partition(" ")[0].upper()
            if verb in {"INSERT", "UPDATE", "DELETE"}:
                writes.append(verb)
                if rows:
                    reads -= 1  # RETURNING also calls fetchall().
            return result

        overrides = feature_overrides(case) if COMPILER else {}

        def sync_body():
            if case.id().startswith("timezones."):
                # Django's setting_changed signal only invalidates wrappers
                # on the test thread. A reused asgiref thread has its own.
                from django.test.signals import update_connections_time_zone  # noqa: PLC0415

                update_connections_time_zone(setting="USE_TZ")
            with ExitStack() as stack:
                for alias, flags in overrides.items():
                    stack.enter_context(patch.multiple(connections[alias].features, **flags))
                return method()

        async def parity():
            if case.id() in ATOMIC_TESTS:
                await transaction_operations(method)
            elif inspect.iscoroutinefunction(method):
                await method()
            else:
                await runner.compilation.run(case.id(), sync_body)

        with (
            patch.object(async_orm._Statement, "fetchall", record),
            patch.object(async_orm._Pool, "_execute_on", record_sql),
        ):
            if COMPILER or inspect.iscoroutinefunction(method) or case.id() in ATOMIC_TESTS:
                with operation_runner(case, parity) as submit:
                    submit()
            else:
                sync_operations(case, method)
        if case.id() in REQUIRED_READS:
            case.assertGreater(reads, 0, "no loop read in upstream test")
        if case.id() in NO_SQL_TESTS:
            case.assertEqual(reads, 0, "unexpected loop read in upstream test")
        if case.id() in WRITE_SQL:
            case.assertEqual(writes, WRITE_SQL[case.id()].split() if WRITES else [], "unexpected loop writes")
        if writes:
            runner.written.add(case.id())
        if type(case).__name__ == "AsyncQuerySetTest" and method.__name__ in READS:
            case.assertEqual(reads, READS[method.__name__], "unexpected number of loop reads")
            runner.covered.add(method.__name__)
        elif reads:
            runner.covered.add(case.id())

    return run


class ParityResult(TextTestResult):
    """Retain test identities even after unittest has emptied the suite."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.running = None
        self.started = []
        self.passed = []
        self.failure_types = []
        self.fixture_skips = []
        self.subtest_passes = Counter()
        self.subtest_skips = Counter()

    def startTest(self, test):
        super().startTest(test)
        self.running = test
        self.started.append(test.id())

    def stopTest(self, test):
        self.running = None
        super().stopTest(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.append(test.id())

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        cls = err[0]
        self.failure_types.append(f"{test.id()} ({cls.__module__}.{cls.__qualname__})")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is None:
            # A successful subtest's ID calls repr() on its parameters,
            # which can evaluate a QuerySet. Count passes by parent instead.
            self.subtest_passes[test.id()] += 1

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if self.running is None:
            self.fixture_skips.append(test.id())
        elif test is not self.running:
            self.subtest_skips[self.running.id()] += 1


def skip_id(test):
    name = test.id()
    if getattr(test, "test_case", None) is not None:
        # unittest includes repr() of subtest parameters in the ID. Two
        # processes cannot share the address of e.g. an EmailMessage.
        # Preserve the type, other arguments and the full skip reason.
        return re.sub(r"(?<= object at )0x[0-9a-fA-F]+(?=>)", "<address>", name)
    return name


class ParityRunner(DiscoverRunner):
    def get_resultclass(self):
        return ParityResult

    def run_suite(self, suite, **kwargs):
        # Capture discovery before unittest drops references to completed
        # cases. A class-level SkipTest can prevent all its methods starting.
        self.selected = sorted(test.id() for test in iter_test_cases(suite))
        return super().run_suite(suite, **kwargs)

    def suite_result(self, suite, result, **kwargs):
        skipped = [(skip_id(test), reason) for test, reason in result.skipped]
        self.outcomes = {
            "count": result.testsRun,
            "selected": self.selected,
            "started": sorted(result.started),
            "passed": sorted(result.passed),
            "skipped": sorted(name for name, _ in skipped),
            "skip_reasons": sorted(f"{name} ({reason})" for name, reason in skipped),
            "expected_failures": sorted(test.id() for test, _ in result.expectedFailures),
            "failure_types": sorted(result.failure_types),
            "fixture_skips": sorted(result.fixture_skips),
            "subtest_passes": result.subtest_passes,
            "subtest_skips": result.subtest_skips,
        }
        return super().suite_result(suite, result, **kwargs)


def verify_outcomes(expected, actual):
    if expected.keys() != actual.keys() or expected["count"] != actual["count"]:
        raise RuntimeError("Upstream test run counts or outcome fields differ")
    for status in expected.keys() - {"count"}:
        stock = Counter(expected[status])
        bolt = Counter(actual[status])
        if stock != bolt:
            raise RuntimeError(f"Upstream {status} differ. Missing {stock - bolt}, additional {bolt - stock}")

    # A skipped subtest prevents unittest from calling addSuccess for its
    # parent. Neither skipped fixtures nor subtests increment testsRun.
    started = Counter(expected["started"])
    skipped = started & Counter(expected["skipped"])
    partial = started - skipped - Counter(expected["passed"]) - Counter(expected["expected_failures"])
    if missing := partial - Counter(expected["subtest_skips"]):
        raise RuntimeError(f"Missing test outcomes for {missing}")
    print(
        f"Matched Django outcomes for {expected['count']} tests out of {len(expected['selected'])} discovered. "
        f"{len(expected['passed'])} passed, {skipped.total()} skipped, "
        f"{len(expected['expected_failures'])} expected failures, {partial.total()} with skipped subtests."
    )
    if expected["subtest_passes"] or expected["subtest_skips"]:
        print(
            f"Subtests passed {sum(expected['subtest_passes'].values())}, skipped {sum(expected['subtest_skips'].values())}."
        )
    if expected["fixture_skips"]:
        print("Additional fixture skips", dict(Counter(expected["fixture_skips"])))


class TransactionRunner(ParityRunner):
    """Run fixtures, sync transactions and cleanup on the same Django thread."""

    def get_resultclass(self):
        runner = self

        class TransactionResult(ParityResult):
            def startTest(self, test):
                super().startTest(test)
                runner.compilation.active = test.id(), runner.loop

            def stopTest(self, test):
                runner.compilation.active = None
                super().stopTest(test)

        return TransactionResult

    def run_suite(self, suite, **kwargs):
        from django_bolt import async_orm  # noqa: PLC0415

        self.compilation = CompilerCoverage()
        self.routes = Counter()
        pool = async_orm._Pool
        codes = (pool.fetch.__code__, pool.insert.__code__, pool.command.__code__)

        def record(code, offset, result):
            active = self.compilation.active
            if active and result is not None:
                if _get_running_loop() is not active[1]:
                    raise RuntimeError("Driver ran outside the caller loop")
                self.routes[active[0].rsplit(".", 2)[1], code.co_name] += 1

        async def run():
            self.loop = asyncio.get_running_loop()
            self.result = await sync_to_async(super(TransactionRunner, self).run_suite)(suite, **kwargs)

        with (
            self.compilation.monitor(),
            monitor_codes(sys.monitoring.events.PY_RETURN, codes, record),
            operation_runner(TestCase(), run) as submit,
        ):
            submit()
        return self.result

    def verify(self):
        # Only the autocommit reads and writes may use the loop pool. Django's
        # outer TestCase transactions and manual commit mode keep every query.
        # Django 6.1 adds two robust on_commit() tests with functools.partial.
        # Both check the saved row. Only the autocommit test inserts on the loop.
        partial_callbacks = django.VERSION >= (6, 1)
        expected = Counter(
            {
                ("AtomicTests", "fetch"): 21,
                ("AtomicErrorsTests", "fetch"): 1,
                ("AtomicMergeTests", "fetch"): 2,
                ("DurableTransactionTests", "fetch"): 4,
                ("TestConnectionOnCommit", "fetch"): 22 if partial_callbacks else 20,
            }
        )
        if WRITES:
            expected.update(
                {
                    ("AtomicErrorsTests", "insert"): 1,
                    ("AtomicMiscTests", "insert"): 2,
                    ("TestConnectionOnCommit", "insert"): 3 if partial_callbacks else 2,
                }
            )
        if self.routes != expected:
            raise RuntimeError(f"Unexpected transaction routes: {self.routes} != {expected}")
        hooks = "transaction_hooks.tests.TestConnectionOnCommit.test_"
        self.compilation.require(hooks + "db_query_in_hook", compiler.SQLCompiler)
        self.compilation.require(
            hooks + "executes_immediately_if_no_transaction", compiler.SQLInsertCompiler, on_loop=WRITES
        )
        for name in ("AtomicInsideTransactionTests", "AtomicWithoutAutocommitTests", "DurableTests"):
            case = f"transactions.tests.{name}.test_commit"
            self.compilation.require(case, compiler.SQLInsertCompiler, on_loop=False)
            self.compilation.require(case, compiler.SQLCompiler, on_loop=False)
        print(f"Verified {self.routes.total()} autocommit statements on the loop and synchronous transaction affinity")


class AuthFixtures:
    def _fixture_teardown(self):
        # AuthRouter deliberately denies migrations on one database. Flush
        # both databases after the test so usernames cannot leak across cases.
        with override_settings(DATABASE_ROUTERS=[]):
            super()._fixture_teardown()


class BoltRunner(ParityRunner):
    def run_tests(self, *args, **kwargs):
        self.compilation = CompilerCoverage()
        self.native = Counter()
        with self.compilation.monitor() if COMPILER and not NATIVE else nullcontext():
            return super().run_tests(*args, **kwargs)

    def build_suite(self, *args, **kwargs):
        suite = super().build_suite(*args, **kwargs)
        self.covered = set()
        self.written = set()
        local, bridged = TestSuite(), TestSuite()
        classes = {}
        for case in iter_test_cases(suite):
            name = case._testMethodName
            method = getattr(case, name)
            if not self.bridge(case, method):
                local.addTest(case)
                continue
            # Only bridged tests need committed fixtures visible to the
            # worker. Keep ordinary TestCase transactions for the rest.
            cls = type(case)
            if cls not in classes:
                apps = [cls.__module__.split(".")[0]]
                if MODELS and "async" in apps:
                    apps.extend(("django.contrib.sessions", "django.contrib.auth"))
                if not CONTRIB and apps[0] in {"m2m_through_regress", "multiple_database", "proxy_models"}:
                    apps.extend(("django.contrib.auth", "django.contrib.contenttypes"))
                # The upstream base class adds the type handlers during class setup.
                if "postgres_tests" in apps and any(base.__name__ == "PostgreSQLTestCase" for base in cls.__mro__):
                    apps.append("django.contrib.postgres")
                if CONTRIB:
                    apps.extend(contrib.DEPENDENCIES.get(apps[0], ()))
                if "extra_regress" in apps:
                    apps = None  # Auth fixtures require the full post_migrate signal.
                bases = (cls,)
                options = {}
                if cls.__module__ == "multiple_database.tests":
                    if cls.__name__ == "AuthTestCase":
                        bases = (AuthFixtures, cls)
                    elif cls.__name__ == "RouterTestCase":
                        # This suite simulates replicas with matching ContentType IDs.
                        options["reset_sequences"] = True
                classes[cls] = type(
                    cls.__name__,
                    bases,
                    {
                        **options,
                        "__module__": cls.__module__,
                        "available_apps": apps,
                        "_databases_support_transactions": staticmethod(lambda: False),
                    },
                )
            case.__class__ = classes[cls]
            adapter = native_test if NATIVE else bolt_test
            setattr(case, name, adapter(case, method, self))
            bridged.addTest(case)
        return TestSuite((local, bridged))

    def bridge(self, case, method):
        if NATIVE:
            return True
        if case.id() in ATOMIC_TESTS:
            return WRITES
        if (
            case.id() in SYNC_TESTS
            or case.id() in NO_SQL_TESTS
            or case.id() in WRITE_ONLY_TESTS
            or inspect.iscoroutinefunction(method)
        ):
            return True
        if not (EXTENDED or ADDITIONAL) or case.id().startswith("async.") or not isinstance(case, TestCase):
            return False
        # Preserve transaction, query-count, thread-local feature overrides,
        # and GC assertions in their original execution environment.
        names = inspect.unwrap(method).__code__.co_names
        return not {
            "assertNumQueries",
            "connection",
            "connections",
            "select_for_update",
            "TransactionNow",  # Requires the outer TestCase transaction across two updates.
            "setup_gc_debug",
            "atomic",
        }.intersection(names)


class FieldTables:
    """Avoid unrelated generated columns requiring optional ICU collations."""

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label == "model_fields":
            if MODELS:
                return not (model_name or "").startswith("generatedmodeloutputfielddbcollation")
            return model_name in {
                "foo",
                "bigd",
                "datamodel",
                "uuidmodel",
                "nullableuuidmodel",
                "jsonmodel",
                "nullablejsonmodel",
            }
        return None


def baseline(report, args=None):
    configure(args=args)
    print(f"Django {django.get_version()} baseline", flush=True)
    runner = ParityRunner(interactive=False, verbosity=1)
    if runner.run_tests(SUITES):
        sys.exit(1)
    report.write_text(json.dumps(runner.outcomes))


def parse_args(argv=None):
    # Suite selection uses the full flag names before importing test apps.
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--server-binding", action="store_true", help="Use PostgreSQL parameter binding and preparation"
    )
    parser.add_argument("--require-native", action="store_true", help="Require Rust SQL for all Bolt dispatches")
    parser.add_argument("--report", type=Path, help="Write verified test identities and SQL counts as JSON")
    parser.add_argument("--writes", action="store_true", help="Also verify opt-in on-loop ORM writes")
    parser.add_argument("--compiler", action="store_true", help="Pass whole sync tests through sync_to_async")
    parser.add_argument(
        "--owned",
        action="store_true",
        help="Keep Django's test classes and connection ownership with --compiler --writes --require-native",
    )
    parser.add_argument("--standalone", action="store_true", help="Run django_bolt.orm on standard asyncio loops")
    parser.add_argument(
        "--disable-native", action="store_true", help="Disable native compilation. --native should then fail."
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument(
        "--transactions", action="store_true", help="Run full Django transaction and commit hook tests"
    )
    selection.add_argument("--postgres", action="store_true", help="Run PostgreSQL extensions and generated fields")
    selection.add_argument(
        "--connections", action="store_true", help="Run cursor and serializer tests in Django's transactions"
    )
    selection.add_argument("--additional", action="store_true", help="Run contrib, form and serializer ORM cases")
    selection.add_argument("--native", action="store_true", help="Require native SELECTs on loop-built QuerySets")
    selection.add_argument("--extended", action="store_true", help="Run complete upstream ORM test modules")
    selection.add_argument(
        "--extra", action="store_true", help="Run additional database functions, validation, deletion and hook cases"
    )
    selection.add_argument("--models", action="store_true", help="Run field, form, routing and time zone suites")
    args = parser.parse_args(argv)
    if args.connections and not args.owned:
        parser.error("--connections requires --owned to preserve Django's TestCase transactions")
    if args.owned:
        if args.transactions or args.native:
            parser.error("--owned cannot be combined with --transactions or --native")
        if not (args.compiler and args.writes and args.require_native):
            parser.error("--owned requires --compiler --writes --require-native")
    return args


def configure(*, standalone=False, args=None):
    if args is None:
        args = parse_args()
    params = conninfo_to_dict(os.environ["DJANGO_BOLT_TEST_POSTGRES_DSN"])
    settings.configure(
        SECRET_KEY="orm-parity",
        # Match Django's runtests.py. The PostgreSQL tests install and remove the app.
        SILENCED_SYSTEM_CHECKS=["postgres.E005"] if POSTGRES else [],
        # A router makes implicit aliases ineligible for direct sync_to_async calls.
        DATABASE_ROUTERS=[] if NATIVE or POSTGRES else [FieldTables()],
        MIGRATION_MODULES={"auth": None, "contenttypes": None},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth", *APPS],
        ROOT_URLCONF=__name__,
        DEFAULT_AUTO_FIELD=global_settings.DEFAULT_AUTO_FIELD,
        USE_TZ=False,
        DATABASES={
            "default": {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": params.pop("dbname", "postgres"),
                "USER": params.pop("user", ""),
                "PASSWORD": params.pop("password", ""),
                "HOST": params.pop("host", ""),
                "PORT": params.pop("port", ""),
                "OPTIONS": {**params, "server_side_binding": True, "prepare_threshold": 1}
                if args.server_binding
                else params,
                "TEST": {"NAME": f"bolt_parity_{secrets.token_hex(8)}"},
            }
        },
    )
    if args.disable_native:
        settings.BOLT_ASYNC_ORM_NATIVE = False
    if standalone:
        # Register the app only in the candidate process. Let AppConfig.ready()
        # activate reads, just as it would in an ordinary Django deployment.
        settings.INSTALLED_APPS.append("django_bolt.orm")
        settings.BOLT_ASYNC_ORM_WRITES_ON_LOOP = WRITES
    if MODELS:
        settings.INSTALLED_APPS.append("django.contrib.sessions")
    if EXTRA or MODELS:
        # The upstream db_functions migration installs pgcrypto for its
        # SHA text tests. These independent suites only need the models.
        settings.MIGRATION_MODULES["db_functions"] = None
    if TRANSACTIONS:
        # SavepointTests checks Django's deprecation warning as an exception.
        warnings.simplefilter("error", RemovedAfterNextVersionWarning)
    if EXTENDED or ADDITIONAL:
        for category in (RemovedAfterNextVersionWarning, RemovedInNextVersionWarning, RuntimeWarning):
            warnings.simplefilter("error", category)
        settings.TEMPLATES = [{"BACKEND": "django.template.backends.django.DjangoTemplates"}]
        settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
        settings.INSTALLED_APPS.append("django.contrib.sites")
        settings.SITE_ID = 1
    if CONTRIB:
        contrib.configure(settings)
    settings.DATABASES["other"] = {
        **settings.DATABASES["default"],
        "TEST": {"NAME": f"bolt_other_{secrets.token_hex(8)}"},
    }
    django.setup()
    # Apply PostgreSQL-specific expected failures before wrapping test methods.
    connections["default"].creation.mark_expected_failures_and_skips()


def sql_totals(coverage):
    totals = {
        "loop_submitted": coverage.sent,
        "loop_stale_retries": coverage.trace.stale_retries,
        "loop_completed": coverage.completed,
        "local_submitted": coverage.local,
        "local_completed": coverage.local_completed,
        "local_rewritten_completed": coverage.local_rewritten_completed,
        "independent": coverage.independent,
        "django_compiler_calls": coverage.fallbacks.total(),
    }
    if coverage.independent_compilations:
        totals["independent_compilations"] = coverage.independent_compilations.total()
    if coverage.local_repeated_completed:
        totals["local_repeated_completed"] = coverage.local_repeated_completed
    return totals


def compiler_sites(coverage):
    """Make each call traceable even when the caller is another Django method."""
    return [
        {"case": case, "caller": caller, "compiler": compiler, "calls": count}
        for (case, caller, compiler), count in sorted(coverage.as_sql_sites.items())
    ]


def report_data(outcomes, coverage, flags):
    data = {
        "django": django.get_version(),
        "flags": sorted(flags),
        "outcomes": outcomes,
    }
    if coverage:
        data["sql"] = sql_totals(coverage)
        data["sql_by_test"] = dict(coverage.sql_by_test)
        data["as_sql_callers"] = coverage.as_sql_callers
        data["as_sql_sites"] = compiler_sites(coverage)
        if coverage.fixtures is not None:
            data["fixture_sql"] = sql_totals(coverage.fixtures)
            data["fixture_as_sql_callers"] = coverage.fixtures.as_sql_callers
            data["fixture_as_sql_sites"] = compiler_sites(coverage.fixtures)
    return data


def save_report(args, outcomes, coverage):
    """Record matched outcomes only after behavioral and routing checks pass."""
    if args.report is None:
        return
    data = report_data(outcomes, coverage, (name for name, enabled in vars(args).items() if enabled is True))
    args.report.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


def main(report, args=None):
    if args is None:
        args = parse_args()
    # Isolate dynamic models and global registrations made by upstream tests.
    process = multiprocessing.get_context("spawn").Process(target=baseline, args=(report, args))
    process.start()
    process.join()
    if process.exitcode:
        return 1
    configure(standalone=STANDALONE, args=args)
    label = "Bolt ORM with Django-owned connections" if args.owned else "Bolt on-loop ORM"
    print(label + (" (standalone asyncio)" if STANDALONE else ""), flush=True)
    with (
        nullcontext()
        if STANDALONE
        else override_settings(BOLT_ASYNC_ORM_ON_LOOP=True, BOLT_ASYNC_ORM_WRITES_ON_LOOP=WRITES)
    ):
        runner_class = TransactionRunner if TRANSACTIONS or args.owned else BoltRunner
        runner = runner_class(interactive=False, verbosity=1)
        coverage = StatementCoverage() if args.require_native else None
        with coverage.monitor() if coverage else nullcontext():
            if runner.run_tests(SUITES):
                return 1
        if coverage:
            coverage.verify(owned=args.owned)
        verify_outcomes(json.loads(report.read_text()), runner.outcomes)
        verify_routes(args, runner)
        save_report(args, runner.outcomes, coverage)
    return 0


def verify_routes(args, runner):
    if TRANSACTIONS:
        runner.verify()
        return
    if args.owned:
        # Stock fixtures decide transaction ownership. Assertions about
        # specific adapter paths belong to their separate runs below.
        return
    if NATIVE:
        if missing := set(SUITES) - runner.covered:
            raise RuntimeError(f"Missing upstream native coverage: {missing}")
        print(
            f"Verified {runner.native['compiled']} native SELECTs and "
            f"{runner.native['rows']} native row batches across {len(runner.covered)} cases"
        )
        print(
            f"Verified native SQL for {runner.native['completed']} completed statements "
            f"({runner.native['builder_sql']} builder, {runner.native['resolved_sql']} resolved, "
            f"{runner.native['unmatched']} unmatched)"
        )
        print(
            f"Verified {runner.native['annotation']} annotation plans. "
            f"Native SELECTs included {runner.native['JOIN']} with joins, "
            f"{runner.native['GROUP BY']} with GROUP BY and {runner.native['HAVING']} with HAVING"
        )
        if WRITES:
            print(
                f"Verified {runner.native['native_writes']} native statements in {runner.native['writes']} loop writes "
                f"({runner.native['insert']} inserts, {runner.native['update']} updates, "
                f"{runner.native['bulk_update']} bulk updates, {runner.native['delete']} deletes)"
            )
        return
    print("Verified loop reads in", len(runner.covered), "cases")
    if WRITES:
        print("Verified loop writes in", len(runner.written), "cases")
        if missing := WRITE_SQL.keys() - runner.written:
            raise RuntimeError(f"Missing upstream loop write coverage: {missing}")
    elif runner.written:
        raise RuntimeError(f"Unexpected loop writes: {runner.written}")
    if missing := (READS.keys() | REQUIRED_READS) - runner.covered:
        raise RuntimeError(f"Missing upstream loop coverage: {missing}")
    if COMPILER:
        runner.compilation.verify()


if __name__ == "__main__":
    options = parse_args()
    with tempfile.TemporaryDirectory() as directory:
        sys.path.insert(0, str(upstream_tests(directory)))
        sys.exit(main(Path(directory) / "baseline.json", options))
