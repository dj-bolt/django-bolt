"""Check the weekly updater without access to the network."""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

updater = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/update_openapi_assets.py"))
select_version = updater["select_version"]
verified_digest = updater["verified_digest"]


def test_only_upgrade_to_stable_versions_in_the_same_major():
    assert select_version("2.5.3", ["2.5.1", "3.0.0", "2.10.0", "2.9.0", "2.11.0-beta"]) == "2.10.0"
    assert select_version("2.5.3", ["2.4.0"]) == "2.5.3"


def test_require_matching_cdn_and_source_bytes():
    with pytest.raises(ValueError, match="source"):
        verified_digest("url", b"cdn", b"source", {})


def test_reject_changed_content_at_an_existing_pin():
    with pytest.raises(ValueError, match="changed"):
        verified_digest("url", b"new", b"new", {"url": "sha384-old"})


@pytest.mark.parametrize("origin", ["", "https://example.com", "*, *"])
def test_cdn_must_allow_cross_origin_requests(origin):
    with pytest.raises(ValueError, match="cross-origin"):
        updater["require_cors"]("url", origin)
    updater["require_cors"]("url", "*")
