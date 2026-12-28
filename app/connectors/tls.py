import ssl
import sys
from pathlib import Path

import certifi

_SECURE_SCHEMES = {
    "bolt+s": "bolt",
    "neo4j+s": "neo4j",
}


def verified_driver_uri(uri: str) -> tuple[str, bool]:
    """Return a URI that allows a custom SSL context, plus whether TLS is required.

    The Neo4j driver rejects ``ssl_context`` with ``neo4j+s`` / ``bolt+s``.
    Those schemes are rewritten to ``neo4j`` / ``bolt`` and TLS is enabled
    separately so certificate verification stays on.
    """
    scheme, separator, rest = uri.partition("://")
    if not separator:
        return uri, False
    rewritten = _SECURE_SCHEMES.get(scheme)
    if rewritten is None:
        return uri, False
    return f"{rewritten}://{rest}", True


def build_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    """Build a verifying TLS context using system CAs, certifi, and Windows stores."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_default_certs()
    context.load_verify_locations(cafile=certifi.where())
    if sys.platform == "win32":
        _load_windows_store_certs(context)
    if ca_file:
        path = Path(ca_file)
        if not path.is_file():
            raise FileNotFoundError(f"Neo4j TLS CA file not found: {ca_file}")
        context.load_verify_locations(cafile=str(path))
    return context


def _load_windows_store_certs(context: ssl.SSLContext) -> None:
    server_auth_oid = "1.3.6.1.5.5.7.3.1"
    for store_name in ("CA", "ROOT"):
        try:
            certificates = ssl.enum_certificates(store_name)
        except PermissionError:
            continue
        for cert, encoding, trust in certificates:
            if encoding != "x509_asn":
                continue
            if trust is not True and server_auth_oid not in trust:
                continue
            try:
                context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(cert))
            except ssl.SSLError:
                continue
