import ssl

from app.connectors.tls import build_ssl_context, verified_driver_uri


def test_verified_driver_uri_rewrites_secure_schemes() -> None:
    uri, tls = verified_driver_uri("neo4j+s://example.databases.neo4j.io")
    assert uri == "neo4j://example.databases.neo4j.io"
    assert tls is True

    uri, tls = verified_driver_uri("bolt+s://localhost:7687")
    assert uri == "bolt://localhost:7687"
    assert tls is True


def test_verified_driver_uri_leaves_other_schemes_unchanged() -> None:
    uri, tls = verified_driver_uri("neo4j+ssc://example.databases.neo4j.io")
    assert uri == "neo4j+ssc://example.databases.neo4j.io"
    assert tls is False


def test_build_ssl_context_requires_certificate_checks() -> None:
    context = build_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.get_ca_certs()
