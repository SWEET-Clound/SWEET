import asyncio
import base64
import json
import ssl
from datetime import UTC, datetime, timedelta
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from ipaddress import ip_address
from pathlib import Path
from threading import Thread
from urllib.request import HTTPSHandler
from urllib.response import addinfourl
from uuid import uuid4

import jwt
import pytest
from alembic import command
from alembic.config import Config
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pydantic import SecretStr

from memory_system.api import JwtAuthenticator
from memory_system.dev import issue_dev_token, migrate_main
from memory_system.event_cipher import EventCipher
from memory_system.settings import Settings


def test_production_migration_rejects_unverified_database_url(monkeypatch) -> None:
    monkeypatch.setenv("MEMORY_ENVIRONMENT", "production")
    monkeypatch.setenv("MEMORY_DATABASE_URL", "postgresql+psycopg://unused/memory?sslmode=require")
    with pytest.raises(ValueError, match="migration database URL must specify sslmode=verify-full"):
        migrate_main()


def test_production_migration_accepts_url_encoded_tls_options(monkeypatch, capsys) -> None:
    monkeypatch.setenv("MEMORY_ENVIRONMENT", "production")
    monkeypatch.setenv(
        "MEMORY_DATABASE_URL",
        "postgresql+psycopg://owner:p%25ss@unused/memory"
        "?sslmode=verify-full&sslrootcert=%2Fcerts%2Froot%20ca.pem",
    )
    config = Config()
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    config.set_main_option("script_location", str(migrations))

    command.upgrade(config, "head", sql=True)

    assert "CREATE TABLE memory_event" in capsys.readouterr().out


@pytest.mark.parametrize("sslmode", ["require", "verify-full&sslmode=disable", "verify-full"])
def test_production_database_requires_full_tls_verification(sslmode: str) -> None:
    options = {
        "_env_file": None,
        "environment": "production",
        "database_url": f"postgresql+psycopg://db.test/memory?sslmode={sslmode}",
        "jwt_issuer": "issuer",
        "jwt_audience": "memory-api",
        "jwks_url": "https://issuer.test/jwks",
        "event_encryption_key": base64.b64encode(bytes(32)).decode(),
    }
    if sslmode == "verify-full":
        assert Settings(**options).build_event_cipher() is not None
    else:
        with pytest.raises(ValueError, match="MEMORY_DATABASE_URL must specify sslmode=verify-full"):
            Settings(**options)


@pytest.mark.parametrize(
    ("environment", "url", "allowed"),
    [
        ("production", None, True),
        ("production", "", True),
        ("production", "https://gateway.test:8443/v1", True),
        ("production", "http://gateway.test/v1", False),
        ("production", "https:///v1", False),
        ("production", "https://gateway.test:bad/v1", False),
        ("production", "https://role:synthetic-secret@gateway.test/v1", False),
        ("production", "https://gateway.test/v1?token=synthetic-secret", False),
        ("production", "https://gateway.test/v1#synthetic-secret", False),
        ("development", "http://127.0.0.1:8000/v1", True),
    ],
)
def test_model_gateway_transport_settings(environment, url, allowed) -> None:
    options = {
        "_env_file": None,
        "environment": environment,
        "database_url": "postgresql+psycopg://db.test/memory?sslmode=verify-full",
        "jwt_issuer": "issuer",
        "jwt_audience": "memory-api",
        "jwks_url": "https://issuer.test/jwks",
        "event_encryption_key": base64.b64encode(bytes(32)).decode(),
        "model_base_url": url,
        "rerank_model": "eval-reranker" if url else None,
    }
    if allowed:
        assert Settings(**options).model_base_url == url
    else:
        with pytest.raises(ValueError, match="MEMORY_MODEL_BASE_URL must be an HTTPS base URL") as error:
            Settings(**options)
        assert "synthetic-secret" not in str(error.value)


@pytest.mark.parametrize("key", [None, "", "not-base64"])
def test_production_rejects_missing_or_invalid_event_encryption_key(key: str | None) -> None:
    with pytest.raises(ValueError, match="MEMORY_EVENT_ENCRYPTION_KEY|event encryption key"):
        Settings(
            _env_file=None,
            environment="production",
            database_url="postgresql+psycopg://db.test/memory?sslmode=verify-full",
            jwt_issuer="issuer",
            jwt_audience="memory-api",
            jwks_url="https://issuer.test/jwks",
            event_encryption_key=key,
        ).build_event_cipher()


def test_production_loads_mounted_event_keys(tmp_path: Path, monkeypatch) -> None:
    primary = base64.b64encode(bytes(32)).decode()
    fallback = base64.b64encode(bytes([1]) * 32).decode()
    primary_path = tmp_path / "primary"
    fallback_path = tmp_path / "fallback"
    primary_path.write_text(primary + "\n", encoding="ascii")
    fallback_path.write_text(fallback + "\n", encoding="ascii")
    monkeypatch.setenv("MEMORY_EVENT_ENCRYPTION_KEY_FILE", str(primary_path))
    monkeypatch.setenv("MEMORY_EVENT_ENCRYPTION_FALLBACK_KEY_FILE", str(fallback_path))
    settings = Settings(
        _env_file=None,
        environment="production",
        database_url="postgresql+psycopg://db.test/memory?sslmode=verify-full",
        jwt_issuer="issuer",
        jwt_audience="memory-api",
        jwks_url="https://issuer.test/jwks",
        event_encryption_rotate=True,
    )
    cipher = settings.build_event_cipher()
    assert cipher is not None and cipher.key_id == EventCipher(primary).key_id
    event_id = str(uuid4())
    old_payload = EventCipher(fallback).encrypt(event_id, "旧正文", {})
    assert cipher.decrypt(event_id, old_payload) == {"content": "旧正文", "metadata": {}}
    with pytest.raises(ValueError, match="configure only one"):
        settings.model_copy(update={"event_encryption_key": SecretStr(primary)}).build_event_cipher()
    fallback_path.write_text(primary + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="primary and fallback event encryption keys must differ"):
        settings.build_event_cipher()
    fallback_path.unlink()
    with pytest.raises(ValueError, match="cannot read MEMORY_EVENT_ENCRYPTION_FALLBACK_KEY_FILE"):
        settings.build_event_cipher()


@pytest.mark.parametrize("url", ["http://issuer.test/jwks", "https:///jwks"])
def test_production_rejects_insecure_or_hostless_jwks_url(url: str) -> None:
    with pytest.raises(ValueError, match="production JWKS URL must use HTTPS"):
        JwtAuthenticator("issuer", "memory-api", url)


@pytest.mark.parametrize("location", ["http://issuer.test/keys", "https://other.test/keys"])
def test_jwks_transport_rejects_redirects(monkeypatch, location: str) -> None:
    url = "https://issuer.test/jwks"

    def redirect(_handler, request):
        assert request.full_url == url
        headers = Message()
        headers["Location"] = location
        response = addinfourl(BytesIO(b""), headers, url, 302)
        response.msg = "Found"
        return response

    monkeypatch.setattr(HTTPSHandler, "https_open", redirect)
    authenticator = JwtAuthenticator("issuer", "memory-api", url)
    assert authenticator.jwks is not None
    with pytest.raises(jwt.exceptions.PyJWKClientConnectionError, match="302"):
        authenticator.jwks.fetch_data()


@pytest.mark.asyncio
async def test_production_jwks_verifies_signature_and_audience(monkeypatch) -> None:
    trusted = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    untrusted = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(trusted.public_key()))
    jwk.update(kid="memory-key", use="sig", alg="RS256")
    authenticator = JwtAuthenticator(
        issuer="memory-issuer", audience="memory-api", jwks_url="https://issuer.test/jwks"
    )
    assert authenticator.jwks is not None
    monkeypatch.setattr(authenticator.jwks, "fetch_data", lambda: {"keys": [jwk]})
    claims = {
        "iss": "memory-issuer",
        "aud": "memory-api",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        "tenant_id": "tenant-a",
        "user_id": "user-a",
        "agent_id": "agent-a",
    }

    def token(key, **overrides):
        return jwt.encode(claims | overrides, key, algorithm="RS256", headers={"kid": "memory-key"})

    assert (await authenticator.authenticate_token(token(trusted))).user_id == "user-a"
    for invalid in (token(untrusted), token(trusted, aud="different-api")):
        with pytest.raises(HTTPException) as exc:
            await authenticator.authenticate_token(invalid)
        assert exc.value.status_code == 401

    jwk["alg"] = "RS384"
    assert authenticator.jwks.jwk_set_cache is not None
    authenticator.jwks.jwk_set_cache.put(None)
    with pytest.raises(HTTPException) as exc:
        await authenticator.authenticate_token(token(trusted))
    assert exc.value.status_code == 401

    def unavailable():
        raise jwt.exceptions.PyJWKClientConnectionError("test connection failure")

    assert authenticator.jwks.jwk_set_cache is not None
    authenticator.jwks.jwk_set_cache.put(None)
    monkeypatch.setattr(authenticator.jwks, "fetch_data", unavailable)
    with pytest.raises(HTTPException) as exc:
        await authenticator.authenticate_token(token(trusted))
    assert exc.value.status_code == 503
    assert exc.value.detail == "jwks_unavailable"


@pytest.mark.asyncio
async def test_production_jwks_rotates_over_verified_https(tmp_path, monkeypatch) -> None:
    keys = {kid: rsa.generate_private_key(public_exponent=65537, key_size=2048) for kid in ("old", "new")}
    published = ["old"]
    requests = []
    now = datetime.now(UTC)
    elapsed = 0.0

    class RefreshClock:
        @staticmethod
        def monotonic():
            return elapsed

    monkeypatch.setattr(jwt.jwks_client, "time", RefreshClock)
    tls_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test JWKS")])
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(tls_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .sign(tls_key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(tls_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)

    class Issuer(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            requests.append(self.path)
            jwks = [json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(keys[kid].public_key()))
                    | {"kid": kid, "use": "sig", "alg": "RS256"} for kid in published]
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"keys": jwks}).encode())

    claims = {"iss": "test-issuer", "aud": "memory-api", "exp": now + timedelta(minutes=5),
              "tenant_id": "tenant", "user_id": "user", "agent_id": "agent"}

    def token(kid):
        return jwt.encode(claims, keys[kid], algorithm="RS256", headers={"kid": kid})

    with ThreadingHTTPServer(("127.0.0.1", 0), Issuer) as server:
        server.socket = server_context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            auth = JwtAuthenticator("test-issuer", "memory-api", f"https://127.0.0.1:{server.server_port}/jwks")
            assert auth.jwks is not None
            auth.jwks.ssl_context = ssl.create_default_context(cafile=str(cert_path))
            invalid = jwt.encode(claims, keys["old"], algorithm="RS384", headers={"kid": "old"})
            missing_kid = jwt.encode(claims, keys["old"], algorithm="RS256")
            for malformed in (invalid, missing_kid):
                with pytest.raises(HTTPException) as exc:
                    await auth.authenticate_token(malformed)
                assert exc.value.status_code == 401
            assert requests == []

            assert (await auth.authenticate_token(token("old"))).user_id == "user"
            assert (await auth.authenticate_token(token("old"))).user_id == "user"
            assert requests == ["/jwks"]
            published[:] = ["new"]
            with pytest.raises(HTTPException) as exc:
                await auth.authenticate_token(token("new"))
            assert exc.value.status_code == 401
            assert requests == ["/jwks"]
            elapsed = 31.0
            assert (await auth.authenticate_token(token("new"))).user_id == "user"
            assert requests == ["/jwks", "/jwks"]
            with pytest.raises(HTTPException) as exc:
                await auth.authenticate_token(token("old"))
            assert exc.value.status_code == 401
        finally:
            await asyncio.to_thread(server.shutdown)
            thread.join()


@pytest.mark.asyncio
async def test_development_token_is_usable_but_cannot_be_enabled_in_production() -> None:
    secret = "development-only-secret-at-least-32-characters"
    settings = Settings(
        _env_file=None,
        environment="development",
        database_url="postgresql+psycopg://unused/unused",
        jwt_issuer="persistent-memory-dev",
        jwt_audience="persistent-memory",
        dev_jwt_secret=secret,
    )
    token = issue_dev_token(settings, "tenant-a", "user-a", "agent-a")
    authenticator = JwtAuthenticator(
        issuer=settings.jwt_issuer,
        audience=settings.jwt_audience,
        jwks_url=None,
        dev_secret=secret,
        environment="development",
    )

    identity = await authenticator.authenticate_token(token)

    assert identity.tenant_id == "tenant-a"
    assert identity.allowed_purposes == {
        "conversation",
        "task",
        "history",
        "support",
        "review",
        "audit",
    }
    assert identity.memory_write is True

    with pytest.raises(ValueError, match="development JWT secret"):
        Settings(
            _env_file=None,
            environment="production",
            database_url="postgresql+psycopg://unused/unused",
            jwt_issuer="https://issuer.example.com/",
            jwt_audience="persistent-memory",
            jwks_url="https://issuer.example.com/.well-known/jwks.json",
            dev_jwt_secret=secret,
        )


def test_shadow_mode_requires_model_configuration() -> None:
    base = {
        "_env_file": None,
        "environment": "development",
        "database_url": "postgresql+psycopg://unused/unused",
        "jwt_issuer": "persistent-memory-dev",
        "jwt_audience": "persistent-memory",
        "dev_jwt_secret": "development-only-secret-at-least-32-characters",
        "extraction_mode": "shadow",
    }

    with pytest.raises(ValueError, match="model extraction"):
        Settings(**base)

    settings = Settings(
        **base,
        model_base_url="https://model.example.com/v1",
        extraction_model="memory-extractor",
    )

    assert settings.extraction_mode == "shadow"


@pytest.mark.asyncio
async def test_jwt_rejects_string_memory_write_claim() -> None:
    secret = "development-only-secret-at-least-32-characters"
    authenticator = JwtAuthenticator(
        issuer="persistent-memory-dev",
        audience="persistent-memory",
        jwks_url=None,
        dev_secret=secret,
        environment="development",
    )
    token = jwt.encode(
        {
            "iss": "persistent-memory-dev",
            "aud": "persistent-memory",
            "exp": datetime.now(UTC) + timedelta(minutes=5),
            "tenant_id": "tenant-a",
            "user_id": "user-a",
            "agent_id": "agent-a",
            "memory_purposes": ["conversation"],
            "memory_write": "false",
        },
        secret,
        algorithm="HS256",
    )

    with pytest.raises(HTTPException) as error:
        await authenticator.authenticate_token(token)

    assert error.value.status_code == 401
