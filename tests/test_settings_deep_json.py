from penna.context.settings import add_local_allow
from penna.task.store import TaskStore


def test_a_deeply_nested_local_settings_file_is_refused_not_a_crash(tmp_path):
    path = tmp_path / "settings.local.json"
    path.write_text("[" * 100_000 + "]" * 100_000, encoding="utf-8")
    assert add_local_allow(path, ["Bash(git status)"]) is False


def test_the_task_store_leaves_no_temporary_files_behind(tmp_path):
    store = TaskStore(tmp_path / "tasks")
    for subject in ("a", "b", "c"):
        store.create(subject=subject)
    leftovers = [p.name for p in (tmp_path / "tasks").iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
