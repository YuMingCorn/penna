from __future__ import annotations

import re
import tempfile
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.context.skill_install import SkillInstallError, install_skills, remove_skill

PROFILE = settings(max_examples=25, deadline=None, derandomize=True, database=None,
                   suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
NAMES = ["tdd", "review", "debug", "bad name", "x.y", "é"]
SKILL_NAME = re.compile(r"\w[\w.-]*")

SOURCE = st.dictionaries(st.sampled_from(NAMES), st.sampled_from(["a skill", "a skill", "a skill", ""]), min_size=1)
OPS = st.lists(st.one_of(
    *[st.tuples(st.just("install"), st.sets(st.sampled_from([*NAMES, "ghost"])), st.booleans())] * 3,
    *[st.tuples(st.just("edit"), st.integers(0, 5), st.just(False))] * 2,
    st.tuples(st.just("remove"), st.sampled_from([*NAMES, "../etc"]), st.just(False)),
), min_size=5, max_size=9)


def write_skill(root: Path, name: str, description: str, version: int) -> dict[str, str]:
    folder = root / name
    folder.mkdir(parents=True, exist_ok=True)
    for stale in folder.glob("extra*.txt"):
        stale.unlink()
    files = {"SKILL.md": f"---\nname: {name}\ndescription: {description}\n---\n\nversion {version}\n",
             f"extra{version}.txt": f"payload {version}\n"}
    for file_name, content in files.items():
        (folder / file_name).write_text(content, encoding="utf-8", newline="\n")
    return files


def tree(folder: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in folder.iterdir()}


@PROFILE
@given(SOURCE, OPS)
def test_skill_install_converges_to_the_source_snapshot_and_leaves_no_staging_folders(source, ops):
    with tempfile.TemporaryDirectory() as td:
        source_dir, dest = Path(td) / "source", Path(td) / "dest"
        versions = {name: 1 for name in source}
        snapshots = {name: write_skill(source_dir, name, description, 1) for name, description in source.items()}
        installed: dict[str, dict[str, str]] = {}
        for op, argument, force in ops:
            if op == "install":
                report = install_skills(str(source_dir), dest, only=argument, force=force)
                expected = set()
                for name, description in source.items():
                    if argument and name not in argument:
                        continue
                    if SKILL_NAME.fullmatch(name) and description and (force or name not in installed):
                        installed[name] = snapshots[name]
                        expected.add(name)
                assert set(report.installed) == expected
            elif op == "edit":
                name = sorted(source)[argument % len(source)]
                versions[name] += 1
                snapshots[name] = write_skill(source_dir, name, source[name], versions[name])
            elif op == "remove":
                if not SKILL_NAME.fullmatch(argument):
                    with pytest.raises(SkillInstallError):
                        remove_skill(argument, dest)
                else:
                    assert remove_skill(argument, dest) == (argument in installed)
                    installed.pop(argument, None)
            present = sorted(p.name for p in dest.iterdir()) if dest.is_dir() else []
            assert present == sorted(installed)
            for name, files in installed.items():
                assert tree(dest / name) == files
