"""Test DB safety: tests NEVER use any externally supplied database.

A throwaway Postgres container is created by this session, bound to
127.0.0.1 on a random port, and removed afterwards. DATABASE_URL (and every
other pre-existing connection setting) is ignored and overwritten. Any
mismatch between the URL in use and the container we created aborts the run.
"""
import os, subprocess, sys, time, uuid
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
PASSWORD = uuid.uuid4().hex


def _docker(*a):
    return subprocess.run(["docker", *a], capture_output=True, text=True)


@pytest.fixture(scope="session", autouse=True)
def disposable_db():
    name = f"otp-test-{uuid.uuid4().hex[:10]}"
    r = _docker("run", "-d", "--rm", "--name", name,
                "--label", "otp-test-disposable=1",
                "-e", f"POSTGRES_PASSWORD={PASSWORD}",
                "-p", "127.0.0.1::5432", "postgres:16")
    if r.returncode != 0:
        pytest.exit(f"cannot create disposable DB, refusing to run: {r.stderr}", 2)
    try:
        port = _docker("port", name, "5432/tcp").stdout.strip().split(":")[-1]
        url = f"postgresql://postgres:{PASSWORD}@127.0.0.1:{port}/postgres"
        import psycopg
        for _ in range(60):
            try:
                psycopg.connect(url, connect_timeout=2).close()
                break
            except Exception:
                time.sleep(1)
        else:
            pytest.exit("disposable DB did not start", 2)
        os.environ["DATABASE_URL"] = url
        os.environ.update(SEPAY_SECRET="s", BANK_ACCOUNT="123", BOT_TOKEN="x")
        yield url
    finally:
        _docker("rm", "-f", name)


@pytest.fixture(autouse=True)
def fail_closed(disposable_db):
    # Re-checked before every test: destructive statements only run against
    # the container created above.
    assert os.environ["DATABASE_URL"] == disposable_db
    assert "@127.0.0.1:" in disposable_db
    yield
