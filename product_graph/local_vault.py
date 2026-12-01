"""Install and run a loopback-only OpenBao instance under the checkout."""

import argparse
import hashlib
import ipaddress
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import platform
import shutil
import tarfile
from urllib.request import urlopen

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .storage import write_atomic

VERSION = "2.7.3"
CHECKSUMS_SHA256 = "fca9272db1ed970ad2dfd3c9246cc8a033da875aa7797ddb90254ef93d6ec22e"
RELEASE = f"https://github.com/openbao/openbao/releases/download/v{VERSION}"
VAULT_DIR = Path(__file__).resolve().parents[1] / ".vault"
ADDRESS = "https://127.0.0.1:8200"


def download(directory, name):
    path = directory / name
    if not path.is_file():
        temporary = path.with_suffix(path.suffix + ".part")
        try:
            with urlopen(f"{RELEASE}/{name}", timeout=60) as response, temporary.open("wb") as out:
                shutil.copyfileobj(response, out)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return path


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def install(directory):
    system = platform.system().lower()
    machine = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    if system not in {"linux", "darwin"} or platform.machine().lower() not in machine:
        raise ValueError("Automatic installation supports Linux and macOS on amd64 or arm64.")
    name = f"openbao_{VERSION}_{system}_{machine[platform.machine().lower()]}.tar.gz"
    checksums = download(directory, "checksums.txt")
    if digest(checksums) != CHECKSUMS_SHA256:
        raise ValueError("The OpenBao checksum manifest differs from the pinned release.")
    expected = {field.split()[-1]: field.split()[0] for field in checksums.read_text().splitlines()}
    archive = download(directory, name)
    if digest(archive) != expected[name]:
        raise ValueError("The OpenBao archive does not match the official checksum.")
    with tarfile.open(archive, "r:gz") as release:
        member = release.getmember("bao")
        if not member.isfile():
            raise ValueError("The OpenBao archive is missing the executable.")
        with release.extractfile(member) as binary:
            write_atomic(directory / "bao", binary.read())
    (directory / "bao").chmod(0o700)


def local_certificate(directory):
    certificate = directory / "tls.pem"
    key_file = directory / "tls-key.pem"
    if certificate.exists() and key_file.exists():
        return
    if certificate.exists() or key_file.exists():
        raise ValueError("The local TLS certificate and key pair is incomplete.")
    identity = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Product Graph local OpenBao")])
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(timezone.utc)
    signed = (
        x509.CertificateBuilder()
        .subject_name(identity)
        .issuer_name(identity)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                       critical=False)
        .sign(key, hashes.SHA256())
    )
    write_atomic(key_file, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    write_atomic(certificate, signed.public_bytes(serialization.Encoding.PEM))


def prepare(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    directory.chmod(0o700)
    (directory / "raft").mkdir(mode=0o700, exist_ok=True)
    local_certificate(directory)
    q = json.dumps
    config = f"""api_addr = {q(ADDRESS)}
cluster_addr = "https://127.0.0.1:8201"
listener "tcp" {{
  address = "127.0.0.1:8200"
  cluster_address = "127.0.0.1:8201"
  tls_cert_file = {q(str(directory / "tls.pem"))}
  tls_key_file = {q(str(directory / "tls-key.pem"))}
}}
storage "raft" {{
  path = {q(str(directory / "raft"))}
  node_id = "product-graph-local"
}}
"""
    write_atomic(directory / "bao.hcl", config.encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("install", "serve"))
    args = parser.parse_args()
    os.umask(0o077)
    try:
        prepare(VAULT_DIR)
        if args.command == "install":
            install(VAULT_DIR)
            print(f"OpenBao {VERSION} installed at {VAULT_DIR}.")
        else:
            executable = VAULT_DIR / "bao"
            os.execve(executable, [str(executable), "server", f"-config={VAULT_DIR / 'bao.hcl'}"], {})
    except (OSError, ValueError, KeyError, tarfile.TarError) as error:
        parser.exit(1, f"OpenBao local: {error}\n")


if __name__ == "__main__":
    main()
