from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic

import pytest

from conftest import git


SCRIPT = "client/Assets/Scripts/InventoryManager.cs"


def advance(writer, content="// new remote content\n"):
    (writer / SCRIPT).write_text(content, encoding="utf-8")
    git(writer, "commit", "-qam", "Change script remotely")
    git(writer, "push", "origin", "main")
    return git(writer, "rev-parse", "HEAD")


def test_first_unpinned_info_fetches_and_cooldown_reuses_result(refresh_settings, reference):
    from unity_project_mcp.refresh import RefreshingProject

    settings, writer, _ = refresh_settings
    initial = git(reference, "rev-parse", "HEAD")
    original_file = (reference / SCRIPT).read_bytes()
    service = RefreshingProject(settings)
    updated = advance(writer)

    assert service.invoke("read_file", path=SCRIPT)["commit"] == initial
    assert service.invoke("get_project_info", expected_commit=initial)["commit"] == initial
    first = service.invoke("get_project_info")
    assert first["success"] and first["commit"] == updated
    assert first["meta"]["refresh"]["status"] == "updated"
    assert first["meta"]["refresh"]["checked_at"]
    assert service.invoke("read_file", path=SCRIPT, expected_commit=updated)["data"][0]["text"] == "// new remote content"
    pinned = service.invoke("read_file", path=SCRIPT, expected_commit=initial.upper())
    assert pinned["commit"] == initial and pinned["data"][0]["text"] == "// inventory C#"

    newest = advance(writer, "// newest remote content\n")
    assert service.invoke("get_project_info")["commit"] == updated
    service.next_refresh_at = 0
    assert service.invoke("get_project_info")["commit"] == newest
    assert git(reference, "rev-parse", "HEAD") == initial
    assert (reference / SCRIPT).read_bytes() == original_file


def test_retention_expires_at_replacement_age_and_keeps_two_previous_snapshots(refresh_settings, monkeypatch):
    from unity_project_mcp import refresh

    settings, writer, _ = refresh_settings
    service = refresh.RefreshingProject(settings)
    initial = service.current.commit
    now = monotonic()
    monkeypatch.setattr(refresh, "monotonic", lambda: now)

    def publish(content):
        commit = advance(writer, content + "\n")
        service.next_refresh_at = 0
        assert service.invoke("get_project_info")["commit"] == commit
        return commit

    first = publish("// first")
    now += 300
    second = publish("// second")
    now += 300
    third = publish("// third")
    oldest = service.invoke("get_project_info", expected_commit=initial)
    assert not oldest["success"] and oldest["error"]["code"] == "COMMIT_MISMATCH"

    now += 599
    pinned = service.invoke("read_file", path=SCRIPT, expected_commit=first)
    assert pinned["commit"] == first and pinned["data"][0]["text"] == "// first"
    now += 1
    expired = service.invoke("read_file", path=SCRIPT, expected_commit=first)
    assert not expired["success"] and expired["commit"] == third
    assert expired["error"]["code"] == "COMMIT_MISMATCH"
    pinned = service.invoke("get_project_info", expected_commit=second)
    assert pinned["success"] and pinned["commit"] == second and "refresh" not in pinned["meta"]


def test_failed_refresh_keeps_the_last_usable_commit_across_restart(refresh_settings):
    from unity_project_mcp.refresh import RefreshingProject

    settings, writer, remote = refresh_settings
    service = RefreshingProject(settings)
    initial = service.current.commit
    updated = advance(writer)
    assert service.invoke("get_project_info")["commit"] == updated

    git(writer, "rm", "client/ProjectSettings/ProjectVersion.txt")
    git(writer, "commit", "-qm", "Remove Unity version")
    git(writer, "push", "origin", "main")
    never_published = git(writer, "rev-parse", "HEAD")
    service.next_refresh_at = 0
    invalid = service.invoke("get_project_info")
    assert invalid["success"] and invalid["commit"] == updated
    assert invalid["meta"]["refresh"]["status"] == "failed"
    assert service.invoke("get_project_info")["meta"]["refresh"] == invalid["meta"]["refresh"]
    unknown = service.invoke("read_file", path=SCRIPT, expected_commit=never_published)
    assert not unknown["success"] and unknown["error"]["code"] == "COMMIT_MISMATCH"
    retained = service.invoke("read_file", path=SCRIPT, expected_commit=initial)
    assert retained["commit"] == initial and retained["data"][0]["text"] == "// inventory C#"

    remote.rename(remote.with_name("offline.git"))
    restarted = RefreshingProject(settings)
    offline = restarted.invoke("get_project_info")
    assert offline["success"] and offline["commit"] == updated
    assert offline["meta"]["refresh"]["status"] == "failed"
    assert restarted.invoke("read_file", path=SCRIPT, expected_commit=updated)["success"]
    assert restarted.invoke("read_file", path=SCRIPT, expected_commit=initial)["error"]["code"] == "COMMIT_MISMATCH"


def test_concurrent_info_calls_share_one_fetch(refresh_settings, monkeypatch):
    from unity_project_mcp.refresh import RefreshingProject

    settings, writer, _ = refresh_settings
    service = RefreshingProject(settings)
    updated = advance(writer)
    entered, finish = Event(), Event()
    fetch = service.fetch
    attempts = []

    def wait_for_test(deadline):
        attempts.append(True)
        entered.set()
        assert finish.wait(timeout=5)
        return fetch(deadline)

    monkeypatch.setattr(service, "fetch", wait_for_test)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(service.invoke, "get_project_info")
        assert entered.wait(timeout=5)
        second = executor.submit(service.invoke, "get_project_info")
        finish.set()
        results = [first.result(timeout=10), second.result(timeout=10)]
    assert len(attempts) == 1
    assert [result["commit"] for result in results] == [updated, updated]
    assert results[0]["meta"]["refresh"] == results[1]["meta"]["refresh"]


def test_cache_seed_rejects_hidden_reference_changes(refresh_settings, reference):
    from unity_project_mcp.errors import ProjectError
    from unity_project_mcp.refresh import RefreshingProject

    settings, _, _ = refresh_settings
    git(reference, "update-index", "--assume-unchanged", "--", SCRIPT)
    (reference / SCRIPT).write_text("// concealed change\n", encoding="utf-8")
    with pytest.raises(ProjectError, match="must not hide tracked changes"):
        RefreshingProject(settings)


def test_refreshed_project_rejects_executables_inside_reference(refresh_settings, reference):
    from unity_project_mcp.errors import ProjectError
    from unity_project_mcp.refresh import RefreshingProject

    settings, _, _ = refresh_settings
    fixture_rg = reference / "rg.exe"
    fixture_rg.touch()
    settings.runtime.rg = fixture_rg
    with pytest.raises(ProjectError, match="must be installed outside the reference repository"):
        RefreshingProject(settings)
