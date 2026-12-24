"""Application settings, read from ``BILL_COLLECTOR_*`` environment variables."""

import os
import re
from datetime import time
from ipaddress import IPv6Address, ip_network
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit

from platformdirs import user_data_path
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from bill_collector.connectors import registry


def _default_data_dir() -> Path:
    return user_data_path("bill-collector", appauthor=False)


def _default_providers() -> frozenset[str]:
    """All real providers, unless the variable is there and empty, which means none.

    An empty variable means the default for every other setting, so it is looked at here.
    """
    given = {name.upper(): value for name, value in os.environ.items()}
    if given.get("BILL_COLLECTOR_PROVIDERS") == "":
        return frozenset()
    return frozenset(registry.REAL)


def _host_name(text: str) -> str:
    """A host as browsers send it: lower case, ASCII, and an IPv6 address without brackets."""
    bare = text[1:-1] if text.startswith("[") and text.endswith("]") else text
    if ":" in bare:
        return str(IPv6Address(bare))
    host = bare.encode("idna").decode().lower()
    if not re.fullmatch(r"[a-z0-9._-]+", host):
        raise ValueError("not a host name")
    return host


class Settings(BaseSettings):
    """Settings of one installation; the defaults only listen locally."""

    # Someone may paste a key into key_file, so errors and repr must not show the input.
    model_config = SettingsConfigDict(
        env_prefix="BILL_COLLECTOR_", env_ignore_empty=True, hide_input_in_errors=True
    )

    data_dir: Path = Field(default_factory=_default_data_dir)
    key_file: Path | None = Field(default=None, repr=False)
    host: str = "127.0.0.1"
    # Set by the image: what is not mounted disappears with the container.
    in_container: bool = False
    # For a container whose port is published on this machine only, as compose.yaml does.
    published_locally: bool = False
    port: int = 8080
    public_url: str = "http://localhost:8080"
    allowed_hosts: list[str] = ["localhost", "127.0.0.1"]
    trusted_proxies: list[str] = []
    window_start: time = time(6)
    window_end: time = time(9)
    enable_simulated: bool = False
    # The real providers to offer, written with commas between them, or "none".
    providers: Annotated[frozenset[str], NoDecode] = Field(default_factory=_default_providers)

    @field_validator("providers", mode="before")
    @classmethod
    def _providers_are_split_at_commas(cls, value: object) -> object:
        return value.split(",") if isinstance(value, str) else value

    @field_validator("providers")
    @classmethod
    def _providers_are_known(cls, value: frozenset[str]) -> frozenset[str]:
        names = frozenset(name.strip().lower() for name in value) - {""}
        if names == {"none"}:
            return frozenset()
        if "none" in names:
            raise ValueError("providers: none cannot be combined with other names")
        if not names <= registry.REAL.keys():
            # What was typed is not repeated: it may be anything, also a secret.
            valid = ", ".join(sorted(registry.REAL))
            known = f"the valid names are: {valid}; or none for no provider"
            if not valid:
                known = "there is no real provider yet; write none, or leave the setting out"
            raise ValueError(f"providers names an unknown provider; {known}")
        return names

    @field_validator("public_url")
    @classmethod
    def _public_url_is_an_origin(cls, value: str) -> str:
        """Bring the address to the form in which browsers send it as ``Origin``."""
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise ValueError("public_url must start with http:// or https:// and name a host")
        if url.path not in ("", "/") or url.query or url.fragment or "@" in url.netloc:
            raise ValueError("public_url must have no path, query or sign-in details")
        host = _host_name(url.hostname)
        if ":" in host:
            host = f"[{host}]"
        default_port = 443 if url.scheme == "https" else 80
        port = "" if url.port in (None, default_port) else f":{url.port}"
        return f"{url.scheme}://{host}{port}"

    @field_validator("allowed_hosts")
    @classmethod
    def _allowed_hosts_are_names(cls, value: list[str]) -> list[str]:
        try:
            # "bills.lan." is the same host as "bills.lan", which is what browsers send.
            names = [_host_name(item.removesuffix(".")) for item in value]
            if any(name.endswith(".") for name in names):
                raise ValueError("more than one trailing dot")
            return names
        except ValueError:
            raise ValueError(
                "each of allowed_hosts must be a host name or address, "
                "without wildcard, scheme, port or path"
            ) from None

    @field_validator("trusted_proxies")
    @classmethod
    def _proxies_are_addresses(cls, value: list[str]) -> list[str]:
        for item in value:
            ip_network(item)
        return value

    def in_data_dir(self, path: Path) -> bool:
        """Whether the path leads into the data folder, where no key may be.

        A copy of the data folder must not carry the key that decrypts it.
        """
        return path.resolve().is_relative_to(self.data_dir.resolve())

    @model_validator(mode="after")
    def _key_file_is_kept_apart(self) -> Self:
        if self.key_file and self.in_data_dir(self.key_file):
            raise ValueError("key_file must be outside the data directory")
        return self

    @model_validator(mode="after")
    def _public_url_follows_the_port(self) -> Self:
        if "public_url" not in self.model_fields_set:
            self.public_url = f"http://localhost:{self.port}".removesuffix(":80")
        return self

    @model_validator(mode="after")
    def _window_is_ordered(self) -> Self:
        if self.window_start >= self.window_end:
            raise ValueError("window_start must be before window_end")
        return self
