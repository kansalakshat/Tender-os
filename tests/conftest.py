import os

# Must be set before anything calls compliance.user_agent().
os.environ.setdefault("CONTACT_EMAIL", "tests@nirmaan.invalid")
os.environ.setdefault("DATABASE_URL", "sqlite://")

# Force-empty, not setdefault: a real SMTP_HOST in .env would otherwise make the
# signup tests open a TLS connection to a live mail server and send verification
# mail to addresses like ops@acme.invalid on every run. load_dotenv() does not
# override a key already present in os.environ, so setting it here wins.
os.environ["SMTP_HOST"] = ""
# Force-set for the same reason as SMTP_HOST. app/security.py derives
# https_only() from this, and https_only() decides whether the session cookie is
# issued `secure`. Once a real deployment URL is set in .env -- correct in
# production -- every signed-in test fails, because TestClient speaks plain http
# and a secure cookie is never sent back. Twenty-eight tests broke the moment
# PUBLIC_BASE_URL was pointed at the live site, none for a reason in the code.
os.environ["PUBLIC_BASE_URL"] = "http://testserver"

# Same reasoning: a configured OAuth client would make the "button is hidden when
# unconfigured" test fail depending on whose .env it ran against.
os.environ.pop("GOOGLE_CLIENT_ID", None)
os.environ.pop("GOOGLE_CLIENT_SECRET", None)

import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import Base


@pytest.fixture
def session_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)


@pytest.fixture
def db(session_factory):
    session = session_factory()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def fresh_read_budget():
    """The read throttle counts in memory for the process, and every test client
    is one address. Without this the suite trips it partway through."""
    from app import security
    security._READS.clear()


@pytest.fixture(autouse=True)
def never_send_real_email(monkeypatch, tmp_path):
    """Belt and braces around the env guard above: even if something re-reads .env
    mid-run, no test may reach a real mail server, and no test may append to the
    project's own outbox.log."""
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setattr("app.mailer.OUTBOX", tmp_path / "outbox.log")
    # Read caches are module-level: each test builds its own corpus, and a stamp
    # or a cached page from the previous one must not answer for it. (Rate-limit
    # counters live in each test's own database, so they need no clearing.)
    from app import db, matching

    matching._DIGESTS.clear()
    matching._CANDIDATES.clear()
    db._SHARED.clear()


STATIC = Path(__file__).resolve().parent.parent / "static"


def page_scripts(html: str) -> list[str]:
    """The source of every script a page runs, in page order.

    Scripts are files under /static, so a check on "the page's JavaScript" has to
    read those files. A src that is not under /static, or not on disk, fails here:
    the CSP would block the first and the server would 404 the second.
    """
    out = []
    for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S):
        src = re.search(r'src="([^"]+)"', attrs)
        if not src:
            out.append(body)
            continue
        path = src.group(1).split("?", 1)[0]
        assert path.startswith("/static/"), f"script from outside /static: {path}"
        f = STATIC / path.removeprefix("/static/")
        assert f.is_file(), f"page links {path}, which does not exist"
        out.append(f.read_text(encoding="utf-8"))
    return out


@pytest.fixture(autouse=True)
def private_gem_pace(monkeypatch, tmp_path):
    """GeM's shared pace on a fake clock: no test waits, or slows a real crawl."""
    from app import gem_pace

    clock = [1_000_000.0]
    monkeypatch.setattr(gem_pace, "PATH", str(tmp_path / "pace.db"))
    monkeypatch.setattr(gem_pace, "_now", lambda: clock[0])
    monkeypatch.setattr(gem_pace, "_sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    return clock


@pytest.fixture(autouse=True)
def private_activity_dir(monkeypatch, tmp_path):
    """Crawls in tests beat too; they must not show on a real admin page."""
    monkeypatch.setattr("app.activity.DIR", tmp_path / "activity")


@pytest.fixture(autouse=True)
def no_real_network(request, monkeypatch):
    """No test reaches the internet: a real request fails at once. Tests that need
    answers use httpx.MockTransport, which this does not touch. Only tests marked
    `live` (and run with RUN_LIVE_AI=1) may go out."""
    import httpx

    if request.node.get_closest_marker("live"):
        return

    def refuse(self, request):
        raise AssertionError(f"a test tried the real network: {request.url}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", refuse)
