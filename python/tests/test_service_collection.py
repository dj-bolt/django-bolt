"""Check the CI module list during the full pytest run."""

from __future__ import annotations

from pathlib import Path


def test_service_modules_cover_in_process_tests(request):
    tests = Path(__file__).parent
    listed = (tests / "service_tests.txt").read_text(encoding="utf-8").splitlines()
    required = set()
    for item in request.session.items:
        markers = {mark.name for mark in item.iter_markers()}
        if markers & {"server_integration", "artifact_smoke"}:
            continue
        if markers & {"postgres", "redis"}:
            # The mutation tests copy this directory to a different root.
            required.add("python/tests/" + item.path.relative_to(tests).as_posix())

    missing = sorted(required.difference(listed))
    assert not missing, f"Add these modules to python/tests/service_tests.txt: {missing}"
