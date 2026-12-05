from __future__ import annotations

from pathlib import PurePosixPath

import pytest

from penna.permission import engine

WORKDIR = PurePosixPath("/Users/Corn/Proj")
SPELLINGS = (
    "/Users/Corn/Proj/secrets/x.txt",
    "/users/corn/proj/secrets/x.txt",
    "/USERS/CORN/PROJ/SECRETS/X.TXT",
    "/Users/Corn/proj/Secrets/x.txt",
)


@pytest.fixture
def case_sensitive_file_system(monkeypatch):
    engine._glob_to_regex.cache_clear()
    monkeypatch.setattr(engine, "CASE_INSENSITIVE_PATHS", False)
    yield
    engine._glob_to_regex.cache_clear()


@pytest.mark.skipif(not engine.CASE_INSENSITIVE_PATHS, reason="case-insensitive file systems only")
@pytest.mark.parametrize("spelling", SPELLINGS)
@pytest.mark.parametrize("spec", ["secrets/**", "*.txt", "**/secrets/*"])
def test_a_path_rule_matches_an_absolute_path_whose_directories_differ_only_in_case(spec, spelling):
    assert engine._spec_matches_under(spec, PurePosixPath(spelling), WORKDIR)


@pytest.mark.skipif(not engine.CASE_INSENSITIVE_PATHS, reason="case-insensitive file systems only")
@pytest.mark.parametrize("spelling", ["/users/corn/other/secrets/x.txt", "/users/corn/proj-b/secrets/x.txt",
                                      "/users/corn/secrets/x.txt", "/users/corn"])
def test_a_path_rule_does_not_match_a_path_outside_the_working_directory_in_any_case(spelling):
    assert not engine._spec_matches_under("secrets/**", PurePosixPath(spelling), WORKDIR)


@pytest.mark.parametrize("spelling", SPELLINGS[1:])
def test_a_path_rule_still_tells_directories_apart_by_case_on_a_case_sensitive_file_system(
        spelling, case_sensitive_file_system):
    assert not engine._spec_matches_under("secrets/**", PurePosixPath(spelling), WORKDIR)
    assert engine._spec_matches_under("secrets/**", PurePosixPath(SPELLINGS[0]), WORKDIR)
