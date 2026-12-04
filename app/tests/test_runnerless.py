from plainboard.config import get_config


def test_runnerless_meta_does_not_probe_the_builtin_runner(client, monkeypatch):
    monkeypatch.setenv("PLAINBOARD_RUNNERLESS", "true")
    get_config.cache_clear()

    async def unexpected_probe():
        raise AssertionError("Runnerless installations should not probe the built-in runner")

    monkeypatch.setattr(client.app_ref.state.runner, "providers", unexpected_probe)
    response = client.get("/api/meta")
    assert response.status_code == 200
    meta = response.json()
    assert meta["runnerless"] is True
    assert meta["runner_ok"] is False
    assert meta["providers"] == []


def test_runnerless_is_opt_in(client):
    response = client.get("/api/meta")
    assert response.status_code == 200
    assert response.json()["runnerless"] is False
    assert response.json()["runner_ok"] is True
