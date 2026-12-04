"""Sign a staged IT87 package using the FNPACK-SIGNATURE-V1 format."""

import argparse
import base64
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import tempfile
import unicodedata

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


CHECKSUMS = "META-INF/checksums.json"
CERTIFICATE = "META-INF/developer.crt"
SIGNATURE = "META-INF/signature.json"
CERTIFICATES_PEM = re.compile(
    rb"(?:\s*-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----)+\s*"
)


def compact_json(data):
    # Use the same escaping as Go's encoding/json.
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for char in "<>&\u2028\u2029":
        text = text.replace(char, f"\\u{ord(char):04x}")
    return text.encode("utf-8")


def read_payload(staged):
    files = {}
    for path in staged.rglob("*"):
        name = path.relative_to(staged).as_posix()
        if (name.split("/")[0] == "META-INF" or "\\" in name
                or re.match(r"^[A-Za-z]:", name) or not unicodedata.is_normalized("NFC", name)):
            raise ValueError(f"Invalid package path: {name!r}")
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Unsupported package entry: {name!r}")
        if path.is_file():
            files[name] = path.read_bytes()
    if not files.get("manifest") or not files.get("app.tgz"):
        raise ValueError("Expected manifest and app.tgz in the staged package")

    checksum = hashlib.md5(files["app.tgz"], usedforsecurity=False).hexdigest().encode("ascii")
    manifest = re.sub(rb"(?m)^checksum=[^\n]*\n?", b"", files["manifest"])
    files["manifest"] = manifest.rstrip(b"\r\n") + b"\nchecksum=" + checksum + b"\n"
    return files


def load_credentials():
    key_pem = os.environ.get("FPK_SIGNING_KEY", "").strip()
    certificate_pem = os.environ.get("FPK_SIGNING_CERT", "").strip()
    if not key_pem or not certificate_pem:
        raise ValueError("Configure both FPK_SIGNING_KEY and FPK_SIGNING_CERT")

    certificate_bytes = (certificate_pem + "\n").encode("utf-8")
    if not CERTIFICATES_PEM.fullmatch(certificate_bytes):
        raise ValueError("FPK_SIGNING_CERT must contain only PEM certificate blocks")
    try:
        certificate = x509.load_pem_x509_certificates(certificate_bytes)[0]
        key = serialization.load_pem_private_key(key_pem.encode("utf-8"), password=None)
    except (TypeError, ValueError) as error:
        raise ValueError("Could not load the signing PEM credentials") from error

    public_key = certificate.public_key()
    if not isinstance(key, rsa.RSAPrivateKey) or not isinstance(public_key, rsa.RSAPublicKey):
        raise ValueError("FPK signing requires an RSA private key and RSA certificate")
    if key.public_key().public_numbers() != public_key.public_numbers():
        raise ValueError("The developer certificate does not match the private key")
    if not certificate.not_valid_before_utc <= datetime.now(timezone.utc) <= certificate.not_valid_after_utc:
        raise ValueError("The developer certificate is outside its validity period")
    return key, certificate, certificate_bytes


def checksums_json(files):
    entries = [
        {"path": name, "sha256": hashlib.sha256(files[name]).hexdigest()}
        for name in sorted(files, key=lambda name: name.encode("utf-8"))
    ]
    return compact_json({"version": 1, "hash": "sha256", "files": entries})


def signature_input(fingerprint, checksums):
    return f"FNPACK-SIGNATURE-V1\n{fingerprint}\n".encode("ascii") + checksums


def write_archive(output, files):
    directories = {
        parent.as_posix()
        for name in files for parent in PurePosixPath(name).parents if parent != PurePosixPath(".")
    }
    with gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w", format=tarfile.USTAR_FORMAT) as archive:
            for name in sorted(directories):
                info = tarfile.TarInfo(name)
                info.type, info.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(info)
            for name, data in sorted(files.items()):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o755 if name.startswith("cmd/") else 0o644
                archive.addfile(info, io.BytesIO(data))


def verify_archive(stream, certificate, certificate_bytes):
    files = {}
    seen = set()
    with gzip.GzipFile(fileobj=stream, mode="rb") as compressed:
        with tarfile.open(fileobj=compressed, mode="r:") as archive:
            for member in archive:
                if member.name in seen:
                    raise ValueError(f"Duplicate FPK entry: {member.name!r}")
                seen.add(member.name)
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError(f"Unsupported FPK entry: {member.name!r}")
                with archive.extractfile(member) as contents:
                    files[member.name] = contents.read()
        # Read through the gzip footer to catch truncated or corrupted archives.
        for chunk in iter(lambda: compressed.read(65536), b""):
            if chunk.strip(b"\0"):
                raise ValueError("Unexpected data after the FPK archive")

    if not {CHECKSUMS, CERTIFICATE, SIGNATURE}.issubset(files):
        raise ValueError("FPK is missing signature metadata")
    if files.pop(CERTIFICATE) != certificate_bytes:
        raise ValueError("FPK developer certificate does not match the configured certificate")
    metadata = json.loads(files.pop(SIGNATURE))
    checksums = files.pop(CHECKSUMS)
    if checksums != checksums_json(files):
        raise ValueError("FPK payload does not match its signed checksums")
    fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
    if (not isinstance(metadata, dict) or metadata.get("version") != 1
            or metadata.get("algorithm") != "RSA-SHA256" or metadata.get("certificate_sha256") != fingerprint
            or not isinstance(metadata.get("signature"), str)):
        raise ValueError("Invalid FPK signature metadata")
    try:
        certificate.public_key().verify(
            base64.b64decode(metadata["signature"], validate=True),
            signature_input(fingerprint, checksums),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
    except (InvalidSignature, ValueError) as error:
        raise ValueError("FPK signature verification failed") from error


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("staged", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.output.resolve().is_relative_to(args.staged.resolve()):
            raise ValueError("Write the signed FPK outside the staged package")
        key, certificate, certificate_bytes = load_credentials()
        files = read_payload(args.staged)
        checksums = checksums_json(files)
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
        signature = key.sign(signature_input(fingerprint, checksums), padding.PKCS1v15(), hashes.SHA256())
        files.update({
            CHECKSUMS: checksums,
            CERTIFICATE: certificate_bytes,
            SIGNATURE: compact_json({
                "version": 1,
                "algorithm": "RSA-SHA256",
                "certificate_sha256": fingerprint,
                "signature": base64.b64encode(signature).decode("ascii"),
            }),
        })
        with tempfile.TemporaryDirectory(dir=args.output.parent) as folder:
            candidate = Path(folder) / args.output.name
            with candidate.open("wb") as output:
                write_archive(output, files)
            with candidate.open("rb") as stream:
                verify_archive(stream, certificate, certificate_bytes)
            candidate.replace(args.output)
    except (OSError, EOFError, tarfile.TarError, ValueError) as error:
        parser.exit(1, f"FPK signing failed: {error}\n")
    print(f"Verified signed FPK: {args.output}")


if __name__ == "__main__":
    main()
