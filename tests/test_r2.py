import httpx
import pytest

from app import r2


@pytest.fixture(autouse=True)
def env(monkeypatch):
    for k, v in (("R2_ACCOUNT_ID", "acct"), ("R2_ACCESS_KEY_ID", "AKID"),
                 ("R2_SECRET_ACCESS_KEY", "sekret"), ("R2_BUCKET", "bkt")):
        monkeypatch.setenv(k, v)
    yield
    r2._transport = None


def _mock(monkeypatch, handler):
    monkeypatch.setattr(r2, "_transport", httpx.MockTransport(handler))


def test_put_get_delete_are_signed_and_aimed_at_the_bucket(monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, content=b"bytes")

    _mock(monkeypatch, handler)
    r2.put("docs/1/abc", b"hello", "application/pdf")
    assert r2.get("docs/1/abc") == b"bytes"
    r2.delete("docs/1/abc")
    assert [r.method for r in seen] == ["PUT", "GET", "DELETE"]
    for r in seen:
        assert str(r.url) == "https://acct.r2.cloudflarestorage.com/bkt/docs/1/abc"
        auth = r.headers["authorization"]
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKID/")
        assert "/auto/s3/aws4_request" in auth and "Signature=" in auth
        assert "sekret" not in auth
    assert seen[0].headers["content-type"] == "application/pdf"


def test_errors_never_carry_r2_text(monkeypatch):
    _mock(monkeypatch, lambda req: httpx.Response(403, text="SECRET-DETAIL AccessDenied"))
    with pytest.raises(r2.R2Error) as e:
        r2.put("k", b"x", "image/png")
    assert "SECRET" not in str(e.value)


def test_network_failure_and_missing_env_raise_r2error(monkeypatch):
    def boom(req):
        raise httpx.ConnectError("dns")

    _mock(monkeypatch, boom)
    with pytest.raises(r2.R2Error):
        r2.get("k")
    monkeypatch.delenv("R2_BUCKET")
    with pytest.raises(r2.R2Error):
        r2.get("k")
