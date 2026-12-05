from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from abc import ABC, abstractmethod
from collections.abc import Mapping


class SecretStoreError(RuntimeError):
    pass


class SecretPersistenceUnavailable(SecretStoreError):
    pass


class SecretStore(ABC):
    """Credential storage boundary.

    Implementations never expose secrets through descriptors, settings, logs,
    or process arguments. Callers should keep returned values scoped to the
    provider request that needs them.
    """

    @abstractmethod
    def get(self, provider_id: str, name: str = "api_key") -> str | None:
        raise NotImplementedError

    @abstractmethod
    def set(self, provider_id: str, value: str, name: str = "api_key") -> None:
        raise NotImplementedError

    @abstractmethod
    def delete(self, provider_id: str, name: str = "api_key") -> bool:
        raise NotImplementedError


class EnvironmentSecretStore(SecretStore):
    """Read-only fallback for platforms without a secure credential backend."""

    def __init__(self, environ: Mapping[str, str] | None = None, *, prefix: str = "OIDA_REASONING") -> None:
        self._environ = environ if environ is not None else os.environ
        self._prefix = prefix

    def variable_name(self, provider_id: str, name: str = "api_key") -> str:
        provider = _environment_part(provider_id)
        key = _environment_part(name)
        return f"{self._prefix}_{provider}_{key}"

    def get(self, provider_id: str, name: str = "api_key") -> str | None:
        value = self._environ.get(self.variable_name(provider_id, name))
        return value if value else None

    def set(self, provider_id: str, value: str, name: str = "api_key") -> None:
        del provider_id, value, name
        raise SecretPersistenceUnavailable(
            "no secure credential backend is available; set the documented environment variable instead"
        )

    def delete(self, provider_id: str, name: str = "api_key") -> bool:
        del provider_id, name
        return False


class MacOSKeychainSecretStore(SecretStore):
    """Store credentials in the user's login Keychain through ``security``."""

    def __init__(
        self,
        *,
        executable: str = "/usr/bin/security",
        service: str = "dev.sonicfieldlabs.oida.reasoning",
        timeout_seconds: float = 30.0,
    ) -> None:
        if executable != "/usr/bin/security":
            raise SecretPersistenceUnavailable("macOS Keychain command is unavailable")
        self.executable = executable
        self.service = _identifier(service)
        self.timeout_seconds = timeout_seconds

    def get(self, provider_id: str, name: str = "api_key") -> str | None:
        result = self._run(
            [
                self.executable,
                "find-generic-password",
                "-a",
                _account(provider_id, name),
                "-s",
                self.service,
                "-w",
            ]
        )
        if result.returncode != 0:
            return None
        value = result.stdout.rstrip("\r\n")
        return value or None

    def set(self, provider_id: str, value: str, name: str = "api_key") -> None:
        if not value:
            raise ValueError("secret value cannot be empty")
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError("secret value cannot contain newline or NUL characters")
        # A trailing bare `-w` makes `security` prompt on a terminal. With no
        # terminal it does not read the answer from stdin: it stores an empty
        # password and exits 0, so the write looked successful and every read
        # came back empty. `security -i` takes the whole command on stdin
        # instead, which keeps the secret out of argv, out of `ps` and out of
        # this process's command line, and actually stores it.
        account = _account(provider_id, name)
        command = " ".join(
            [
                "add-generic-password",
                "-U",
                "-a",
                _quote(account),
                "-s",
                _quote(self.service),
                "-w",
                _quote(value),
            ]
        )
        result = self._run([self.executable, "-i"], input_text=command + "\n")
        if result.returncode != 0:
            raise SecretStoreError("macOS Keychain rejected the credential update")
        # A store that cannot return what it just accepted is not a store. This
        # is the check whose absence let an empty write report success.
        if self.get(provider_id, name) != value:
            raise SecretStoreError(
                "macOS Keychain accepted the credential but did not return it"
            )

    def delete(self, provider_id: str, name: str = "api_key") -> bool:
        result = self._run(
            [
                self.executable,
                "delete-generic-password",
                "-a",
                _account(provider_id, name),
                "-s",
                self.service,
            ]
        )
        return result.returncode == 0

    def _run(self, argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                check=False,
                timeout=self.timeout_seconds,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SecretStoreError("macOS Keychain command failed") from exc


class KeyringSecretStore(SecretStore):
    """Optional cross-platform adapter for an installed system keyring."""

    def __init__(self, *, service: str = "dev.sonicfieldlabs.oida.reasoning") -> None:
        try:
            import keyring
        except ImportError as exc:  # pragma: no cover - depends on optional host package
            raise SecretPersistenceUnavailable("the optional keyring package is not installed") from exc
        self._keyring = keyring
        self.service = service

    def get(self, provider_id: str, name: str = "api_key") -> str | None:
        return self._keyring.get_password(self.service, _account(provider_id, name))

    def set(self, provider_id: str, value: str, name: str = "api_key") -> None:
        if not value:
            raise ValueError("secret value cannot be empty")
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError("secret value cannot contain newline or NUL characters")
        self._keyring.set_password(self.service, _account(provider_id, name), value)

    def delete(self, provider_id: str, name: str = "api_key") -> bool:
        try:
            self._keyring.delete_password(self.service, _account(provider_id, name))
        except Exception:
            return False
        return True


class LayeredSecretStore(SecretStore):
    """Let environment variables override a writable secure backend."""

    def __init__(self, environment: EnvironmentSecretStore, writable: SecretStore) -> None:
        self.environment = environment
        self.writable = writable

    def get(self, provider_id: str, name: str = "api_key") -> str | None:
        return self.environment.get(provider_id, name) or self.writable.get(provider_id, name)

    def set(self, provider_id: str, value: str, name: str = "api_key") -> None:
        self.writable.set(provider_id, value, name)

    def delete(self, provider_id: str, name: str = "api_key") -> bool:
        return self.writable.delete(provider_id, name)


def default_secret_store() -> SecretStore:
    environment = EnvironmentSecretStore()
    if sys.platform == "darwin":
        executable = shutil.which("security") or ("/usr/bin/security" if os.path.exists("/usr/bin/security") else None)
        if executable:
            return LayeredSecretStore(environment, MacOSKeychainSecretStore(executable=executable))
    try:
        return LayeredSecretStore(environment, KeyringSecretStore())
    except SecretPersistenceUnavailable:
        return environment


def _quote(value: str) -> str:
    """Quote one argument for `security -i`, which reads a command line."""
    if any(ch in value for ch in ("\r", "\n", "\x00")):
        raise ValueError("Keychain argument cannot contain newline or NUL characters")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _account(provider_id: str, name: str) -> str:
    return f"{_identifier(provider_id)}:{_identifier(name)}"


def _identifier(value: str) -> str:
    normalized = str(value or "").strip()
    matched = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", normalized)
    if matched is None:
        raise ValueError(
            "secret provider/name must start with a letter or number and use at most "
            "128 letters, numbers, dots, underscores, or hyphens"
        )
    return matched.group(0)


def _environment_part(value: str) -> str:
    return _identifier(value).replace(".", "_").replace("-", "_").upper()
