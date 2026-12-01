"""Store and validate origin-bound HTTP credentials through OpenBao KV v2."""

import argparse
from contextlib import contextmanager
from getpass import GetPassWarning, getpass
import os
import re
import ssl
import stat
import sys
from time import monotonic, sleep
from typing import Annotated
import warnings

import httpx
from pydantic import BaseModel, StringConstraints

from .local_vault import ADDRESS, VAULT_DIR
from .storage import site_origin

MOUNT = "product-graph"
KV_INITIALIZING = "Upgrading from non-versioned to versioned data."
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
HEADER = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
UNSAFE_HEADERS = {"connection", "host", "content-length", "transfer-encoding",
                  "upgrade", "te", "trailer", "expect", "proxy-authorization"}


class CredentialError(Exception):
    pass


def https_origin(url):
    parsed = httpx.URL(url)
    if parsed.scheme != "https" or not parsed.host or parsed.userinfo or b"@" in parsed.netloc:
        raise ValueError("Provide an HTTPS URL without credentials.")
    return site_origin(str(parsed))


class CredentialRef(BaseModel, frozen=True):
    workspace: Slug
    account: Slug
    name: Slug

    @property
    def path(self):
        return f"{MOUNT}/data/{self.workspace}/{self.account}/{self.name}"

    @property
    def metadata_path(self):
        return f"{MOUNT}/metadata/{self.workspace}/{self.account}/{self.name}"


class OpenBaoCredentials:
    def __init__(self, address, token, *, ca_file=None):
        if https_origin(address) != address.rstrip("/"):
            raise ValueError("The OpenBao address must be an HTTPS origin without a path, query, or fragment.")
        verify = ssl.create_default_context(cafile=str(ca_file)) if ca_file else True
        self.client = httpx.Client(
            base_url=f"{address.rstrip('/')}/v1/",
            headers={"X-Vault-Token": token},
            follow_redirects=False,
            trust_env=False,
            verify=verify,
            timeout=15,
        )

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.client.close()

    def request(self, method, path, *, allow_missing=False, **kwargs):
        deadline = monotonic() + 10
        while True:
            try:
                response = self.client.request(method, path, **kwargs)
            except httpx.RequestError as error:
                raise CredentialError(f"Could not connect to OpenBao ({type(error).__name__}).") from None
            if response.is_success:
                return response
            if allow_missing and response.status_code == 404:
                return None
            if response.status_code != 400 or not path.startswith(f"{MOUNT}/"):
                break
            try:
                errors = response.json().get("errors", ())
            except (ValueError, AttributeError):
                break
            if not isinstance(errors, list) or not any(
                isinstance(error, str) and error.startswith(KV_INITIALIZING) for error in errors
            ):
                break
            if monotonic() >= deadline:
                raise CredentialError("OpenBao KV v2 was still initializing after 10 seconds (HTTP 400).")
            sleep(0.25)
        raise CredentialError(f"OpenBao returned HTTP {response.status_code} for {method} {path}.")

    def exists(self, ref):
        return self.request("GET", ref.metadata_path, allow_missing=True) is not None

    def setup(self):
        self.wait_until_active()
        mounts = self.request("GET", "sys/mounts").json()["data"]
        current = mounts.get(f"{MOUNT}/")
        if current is None:
            self.request("POST", f"sys/mounts/{MOUNT}", json={
                "type": "kv", "options": {"version": "2"},
            })
        elif current["type"] != "kv" or current.get("options", {}).get("version") != "2":
            raise CredentialError(f"The {MOUNT} mount must use KV v2.")

    def wait_until_active(self):
        deadline = monotonic() + 25
        while True:
            try:
                response = self.client.get("sys/health", timeout=3)
            except httpx.RequestError as error:
                raise CredentialError(f"Could not query OpenBao ({type(error).__name__}).") from None
            if response.status_code == 200:
                return
            if response.status_code == 501:
                raise CredentialError("Initialize OpenBao as the operator before continuing.")
            if response.status_code == 503:
                raise CredentialError("OpenBao is sealed. Unseal it before continuing.")
            if response.status_code not in {429, 472, 473, 474} or monotonic() >= deadline:
                raise CredentialError(f"OpenBao is still inactive (HTTP {response.status_code}).")
            sleep(0.25)

    def put(self, ref, origin, header, value, *, create_only=False):
        origin = https_origin(origin)
        if not HEADER.fullmatch(header) or header.lower() in UNSAFE_HEADERS:
            raise ValueError("Invalid authentication header.")
        if not value or not value.isascii() or not value.isprintable() or value != value.strip():
            raise ValueError("Invalid authentication value.")
        entry = {"data": {
            "origin": origin, "header": header, "value": value,
        }}
        if create_only:
            entry["options"] = {"cas": 0}
        self.request("POST", ref.path, json=entry)

    def check(self, ref, url):
        with self.service_get(ref, url) as response:
            return response.status_code

    def service_get(self, ref, url, *, params=None, auth_headers=None, accept="application/json"):
        return self.service_request(ref, "GET", url, params=params, auth_headers=auth_headers, accept=accept)

    @contextmanager
    def service_request(self, ref, method, url, *, params=None, auth_headers=None, accept="application/json",
                        content=None, media_type=None, files=None):
        url = httpx.URL(url)
        origin = https_origin(url)
        entry = self.request("GET", ref.path).json()["data"]["data"]
        if entry["origin"] != origin:
            raise CredentialError("The credential belongs to a different HTTPS origin.")
        header = entry["header"]
        if auth_headers is not None and header.lower() not in auth_headers:
            raise CredentialError("The credential header does not match the API contract.")
        headers = {"Accept": accept, header: entry["value"]}
        if media_type is not None:
            headers["Content-Type"] = media_type
        try:
            with httpx.Client(follow_redirects=False, trust_env=False, timeout=15) as client:
                with client.stream(method, url, params=params, headers=headers, content=content,
                                   files=files) as response:
                    yield response
        except httpx.RequestError as error:
            raise CredentialError(f"Could not access the service ({type(error).__name__}).") from None


def hidden(prompt):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            return getpass(prompt)
    except (GetPassWarning, EOFError):
        raise CredentialError("Run this command in an interactive local terminal.") from None


def read_token_file(path):
    """Read a workload token without using the terminal or MCP's stdin."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}):
            raise CredentialError("The token file must be a regular file owned by the current user with mode 0400 or 0600.")
        try:
            contents = handle.read(4097)
        except UnicodeDecodeError:
            raise CredentialError("Invalid OpenBao token file format.") from None
    value = contents.rstrip("\r\n")
    if len(contents) > 4096 or not value or re.search(r"[^\x21-\x7e]", value):
        raise CredentialError("Invalid OpenBao token file format.")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--address", default=ADDRESS)
    parser.add_argument("--ca")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="Enable KV v2 after initializing OpenBao")
    for name in ("put", "check"):
        command = commands.add_parser(name)
        for field in CredentialRef.model_fields:
            command.add_argument(field)
    commands.choices["put"].add_argument("origin")
    commands.choices["put"].add_argument("header")
    commands.choices["check"].add_argument("url")
    args = parser.parse_args()
    try:
        token = hidden("OpenBao token: ")
        ca_file = args.ca or (VAULT_DIR / "tls.pem" if args.address.rstrip("/") == ADDRESS else None)
        with OpenBaoCredentials(args.address, token, ca_file=ca_file) as store:
            if args.command == "setup":
                store.setup()
                print(f"KV v2 is available at {MOUNT}/.")
                return 0
            ref = CredentialRef(**{field: getattr(args, field) for field in CredentialRef.model_fields})
            if args.command == "put":
                store.put(ref, args.origin, args.header, hidden("Credential value: "))
                print(f"Credential stored at {ref.path}.")
                return 0
            status = store.check(ref, args.url)
            print(f"HTTP {status}")
            return 0 if 200 <= status < 300 else 1
    except (CredentialError, ValueError, OSError, httpx.InvalidURL) as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
