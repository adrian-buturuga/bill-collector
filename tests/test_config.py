import os
from datetime import time
from pathlib import Path

import pytest
from platformdirs import user_data_path
from pydantic import ValidationError

from bill_collector.config import Settings
from bill_collector.connectors import registry
from bill_collector.connectors.simulated import SimulatedConnector


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.upper().startswith("BILL_COLLECTOR_"):
            monkeypatch.delenv(name)


def test_defaults_are_local_only() -> None:
    s = Settings(_env_file=None)
    assert s.host == "127.0.0.1" and s.enable_simulated is False


def test_remaining_defaults() -> None:
    s = Settings()
    assert s.data_dir == user_data_path("bill-collector", appauthor=False)
    assert s.key_file is None
    assert s.port == 8080
    assert s.public_url == "http://localhost:8080"
    assert s.allowed_hosts == ["localhost", "127.0.0.1"]
    assert s.trusted_proxies == []
    assert (s.window_start, s.window_end) == (time(6), time(9))


def test_values_come_from_prefixed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_PORT", "9000")
    monkeypatch.setenv("BILL_COLLECTOR_ALLOWED_HOSTS", '["bills.lan"]')
    s = Settings()
    assert s.port == 9000 and s.allowed_hosts == ["bills.lan"]


def test_public_address_follows_the_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_PORT", "9000")
    assert Settings().public_url == "http://localhost:9000"
    assert Settings(port=80).public_url == "http://localhost"
    assert Settings(public_url="http://localhost:8080").public_url == "http://localhost:8080"


@pytest.mark.parametrize("relative", ["key", "nested/key", "../data/key", "."])
def test_key_file_inside_data_dir_is_rejected(tmp_path: Path, relative: str) -> None:
    data_dir = tmp_path / "data"
    with pytest.raises(ValidationError, match="outside the data directory"):
        Settings(data_dir=data_dir, key_file=data_dir / relative)


def test_key_file_beside_data_dir_is_accepted(tmp_path: Path) -> None:
    s = Settings(data_dir=tmp_path / "data", key_file=tmp_path / "data.key")
    assert s.key_file == tmp_path / "data.key"


@pytest.mark.parametrize("end", [time(6), time(9)])
def test_window_must_be_ordered(end: time) -> None:
    with pytest.raises(ValidationError, match="window_start must be before window_end"):
        Settings(window_start=time(9), window_end=end)


def test_empty_variables_mean_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", "")
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", "")
    s = Settings()
    assert s.key_file is None
    assert s.data_dir == user_data_path("bill-collector", appauthor=False)


def test_key_given_instead_of_a_path_is_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="
    monkeypatch.chdir(tmp_path)  # so that the key, as a relative path, is inside data_dir
    monkeypatch.setenv("BILL_COLLECTOR_DATA_DIR", ".")
    monkeypatch.setenv("BILL_COLLECTOR_KEY_FILE", key)
    with pytest.raises(ValidationError, match="key_file must be outside") as caught:
        Settings()
    shown = str(caught.value) + repr(caught.value)
    assert "input_value" not in shown
    # pydantic shortens long input, so look for a part of the key too.
    assert key[:8] not in shown and key[-12:] not in shown


@pytest.mark.parametrize(
    ("given", "origin"),
    [
        ("https://bills.example/", "https://bills.example"),
        ("HTTPS://Bills.Example:443", "https://bills.example"),
        ("http://bills.lan:80", "http://bills.lan"),
        ("http://[::1]:8080", "http://[::1]:8080"),
        ("https://părinți.example", "https://xn--prini-rwa77q.example"),
    ],
)
def test_public_url_becomes_an_origin(given: str, origin: str) -> None:
    assert Settings(public_url=given).public_url == origin


@pytest.mark.parametrize(
    "url",
    [
        "bills.lan",
        "ftp://bills.lan",
        "https://",
        "https://bills.lan/app",
        "https://bills.lan/?x",
        "https://user:pass@bills.lan",
        "https://bills.lan:port",
    ],
)
def test_other_public_urls_are_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(public_url=url)


def test_trusted_proxies_are_addresses_or_networks() -> None:
    assert Settings(trusted_proxies=["192.0.2.1", "10.0.0.0/8", "::1"]).trusted_proxies
    for wrong in ("proxy", "*", "10.0.0.1/8"):
        with pytest.raises(ValidationError):
            Settings(trusted_proxies=[wrong])


def test_allowed_hosts_are_normalised() -> None:
    given = ["Bills.LAN", "părinți.example", "192.0.2.1", "::1", "[2001:DB8:0::1]", "my_nas"]
    assert Settings(allowed_hosts=given).allowed_hosts == [
        "bills.lan",
        "xn--prini-rwa77q.example",
        "192.0.2.1",
        "::1",
        "2001:db8::1",
        "my_nas",
    ]


def test_an_allowed_host_drops_one_trailing_dot() -> None:
    given = ["bills.lan.", "părinți.example.", "192.0.2.1."]
    assert Settings(allowed_hosts=given).allowed_hosts == [
        "bills.lan",
        "xn--prini-rwa77q.example",
        "192.0.2.1",
    ]


@pytest.mark.parametrize(
    "host",
    [
        "",
        "*",
        "*.lan",
        "bills.lan:8080",
        "[::1]:8080",
        "http://bills.lan",
        "bills.lan/",
        "bills.lan/app",
        "user@bills.lan",
        "bills lan",
        "a..b",
        ".",
        "bills.lan..",
        "ț" * 70,
    ],
)
def test_other_allowed_hosts_are_refused(host: str) -> None:
    message = "a host name or address, without wildcard, scheme, port or path"
    with pytest.raises(ValidationError, match=message):
        Settings(allowed_hosts=["localhost", host])


@pytest.fixture
def two_real(monkeypatch: pytest.MonkeyPatch) -> None:
    """As if two real providers had been written."""
    for name in ("engie", "ppc"):
        monkeypatch.setitem(registry.REAL, name, SimulatedConnector)


@pytest.mark.usefixtures("two_real")
def test_every_real_provider_is_offered_by_default() -> None:
    assert Settings().providers == {"engie", "ppc"}


@pytest.mark.usefixtures("two_real")
@pytest.mark.parametrize(
    ("given", "chosen"),
    [
        ("ppc", {"ppc"}),
        (" PPC , Engie,ppc,, ", {"engie", "ppc"}),
        ("", set()),
        (" ", set()),
        (",", set()),
        ("none", set()),
        (" NONE ", set()),
        ("None,none,", set()),
    ],
)
def test_providers_are_chosen_by_name(
    monkeypatch: pytest.MonkeyPatch, given: str, chosen: set[str]
) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_PROVIDERS", given)
    assert Settings().providers == chosen


@pytest.mark.usefixtures("two_real")
@pytest.mark.parametrize("given", ["ppc,pcc-secret", "simulated"])
def test_an_unknown_provider_is_refused_with_the_valid_names(
    monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_PROVIDERS", given)
    with pytest.raises(ValidationError, match="valid names are: engie, ppc") as caught:
        Settings()
    assert "secret" not in str(caught.value)


def test_it_says_if_there_is_no_provider_to_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "REAL", {})
    monkeypatch.setenv("BILL_COLLECTOR_PROVIDERS", "ppc")
    message = "there is no real provider yet; write none, or leave the setting out"
    with pytest.raises(ValidationError, match=message):
        Settings()


@pytest.mark.usefixtures("two_real")
@pytest.mark.parametrize("given", ["none,ppc", "engie, NONE"])
def test_none_stands_alone(monkeypatch: pytest.MonkeyPatch, given: str) -> None:
    monkeypatch.setenv("BILL_COLLECTOR_PROVIDERS", given)
    with pytest.raises(ValidationError, match="none cannot be combined with other names"):
        Settings()
