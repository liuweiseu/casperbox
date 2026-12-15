import pytest


@pytest.fixture(autouse=True)
def no_user_plugins(tmp_path_factory, monkeypatch):
    """Keep the user's real plugins (~/.config/casperbox/versions, CASPERBOX_PLUGIN_PATH) out of the tests."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg")))
    monkeypatch.delenv("CASPERBOX_PLUGIN_PATH", raising=False)


@pytest.fixture(autouse=True)
def port_registry(tmp_path_factory, monkeypatch):
    """Keep the shared port registry (/var/tmp/casperbox/ports) out of the tests."""
    d = tmp_path_factory.mktemp("portreg") / "casperbox" / "ports"
    monkeypatch.setenv("CASPERBOX_PORT_REGISTRY", str(d))
    return d
