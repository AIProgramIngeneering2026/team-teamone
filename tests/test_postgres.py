"""Интеграционные проверки на отдельном кластере. PG_BIN — каталог утилит PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from shutil import copyfile
import socket
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread

import pytest

from campusspot.api.errors import DecisionConflictError, GatewayContext, ProposalNotFoundError
from campusspot.http_api import BookingHandler
from campusspot.job_api import BookingAPI
from campusspot.limit_check import FixedClock
from campusspot.storage import migrate_database

pytestmark = pytest.mark.skipif(not os.getenv("PG_BIN"), reason="Set PG_BIN for PostgreSQL tests")
CLOCK = FixedClock(datetime(2029, 1, 1, tzinfo=timezone.utc))
BODY = {"space_id": "CW-10", "start_time": "2030-01-01T09:00:00Z",
        "end_time": "2030-01-01T10:00:00Z"}


@pytest.fixture
def cluster():
    """Проверка управляет исключительно созданным здесь временным сервером."""
    binaries = Path(os.environ["PG_BIN"])
    with TemporaryDirectory(dir=os.getenv("PG_TEST_ROOT")) as root:
        data = Path(root) / "data"
        password = secrets.token_hex(16)
        pwfile = Path(root) / "pw"
        pwfile.write_text(password + "\n", encoding="ascii")
        subprocess.run([binaries / "initdb", "-D", data, "-U", "postgres", "--locale=C",
                        "-E", "UTF8", "-A", "scram-sha-256", "--pwfile", pwfile],
                       check=True, stdout=subprocess.DEVNULL)
        pwfile.unlink()
        # Клиент работает по TCP. У тестового пользователя в CI может не быть
        # доступа к системному каталогу Unix-сокетов /var/run/postgresql.
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write("\nunix_socket_directories = ''\n")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        @contextmanager
        def running():
            ctl = [binaries / "pg_ctl", "-D", data, "-w", "-t", "20"]
            log = Path(root) / "pg.log"
            try:
                subprocess.run([*ctl, "-l", log, "-o",
                                f"-h 127.0.0.1 -p {port}", "start"], check=True)
            except subprocess.CalledProcessError as exc:
                if log.is_file():
                    text = log.read_text(encoding="utf-8", errors="replace")
                    exc.add_note("pg.log:\n" + text.replace(password, "***")[-4000:])
                raise
            try:
                yield
            finally:
                subprocess.run([*ctl, "-m", "fast", "stop"], check=True)

        yield f"postgresql://postgres:{password}@127.0.0.1:{port}/postgres", running


@contextmanager
def serve(api):
    with ThreadingHTTPServer(("127.0.0.1", 0), BookingHandler) as server:
        server.api = api
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def get(port, path, headers=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", path, headers=headers or {})
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_seed_preserves_existing_spaces(cluster):
    from campusspot.storage.postgres import MIGRATIONS, connect

    url, running = cluster
    with running(), connect(url) as conn:
        conn.execute((MIGRATIONS / "001_initial_schema.sql").read_text(encoding="utf8"))
        conn.execute("INSERT INTO spaces (space_id, category, name) VALUES "
                     "('CW-10', 'coworking', 'Existing space')")
        conn.execute((MIGRATIONS / "002_seed_spaces.sql").read_text(encoding="utf8"))
        spaces = {row["space_id"]: row["name"] for row in conn.execute("SELECT * FROM spaces")}
        assert spaces["CW-10"] == "Existing space"
        assert spaces["CW-11"] == "Коворкинг №11"
        assert len(spaces) == 7


def test_transfer_and_booking(cluster, tmp_path):
    from campusspot.storage.transfer import transfer

    url, running = cluster
    source = tmp_path / "old.db"
    migrate_database(source)
    old = BookingAPI(source, clock=CLOCK)
    created = old.create("alice", "student", "booking-1", BODY)
    assert created[0] == 201
    job_id = created[1]["job_id"]
    operator = GatewayContext("operator", "admin")
    _, proposal = old.analyze(operator, job_id)
    decision = {"proposal_id": proposal["proposal_id"], "decision": "accept", "comment": "Проверено"}
    saved = old.decide(operator, job_id, decision)
    with running():
        counts = transfer(source, url)
        assert counts["job_proposals"] == counts["proposal_decisions"] == 1
        assert counts["jobs"] == counts["idempotency_keys"] == 1
        assert counts["job_check_history"] > 0
        assert migrate_database(url) == []
        api = BookingAPI(url, clock=CLOCK)
        assert api.read_proposal(operator, job_id) == saved
        assert api.decide(operator, job_id, decision) == saved
        with pytest.raises(DecisionConflictError):
            api.decide(operator, job_id, dict(decision, decision="reject"))
        with serve(api) as port:
            status, job = get(port, f"/jobs/{job_id}", {
                "X-User-Id": "alice", "X-User-Role": "student",
            })
        assert (status, job) == (200, created[1])
        assert api.read("alice", job_id, result=True) == old.read("alice", job_id, result=True)
        assert api.create("alice", "student", "booking-1", BODY) == created
        with pytest.raises(ValueError, match="пустая"):
            transfer(source, url)
        print("SQLite -> PostgreSQL:", counts, "GET", status, job["status"])

        def book(_):
            return api.create("bob", "student", "booking-2", dict(BODY, space_id="CW-11"))

        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(book, range(2))
        assert first == second and first[0] == 201
        assert api.store.count_active_by_user("bob") == 1


def test_upgrade_completed_booking(cluster, tmp_path, monkeypatch):
    from campusspot.storage import postgres

    url, running = cluster
    operator = GatewayContext("operator", "admin")
    for name in ("001_initial_schema.sql", "002_seed_spaces.sql"):
        copyfile(postgres.MIGRATIONS / name, tmp_path / name)
    with running():
        with monkeypatch.context() as patch:
            patch.setattr(postgres, "MIGRATIONS", tmp_path)
            migrate_database(url)
        old = BookingAPI(url, clock=CLOCK)
        status, job = old.create("alice", "student", "old", BODY)
        assert status == 201
        job_id = job["job_id"]
        before = old.read("alice", job_id, result=True)
        assert migrate_database(url) == ["003_job_proposals.sql"]
        api = BookingAPI(url, clock=CLOCK)
        assert api.read("alice", job_id, result=True) == before
        with pytest.raises(ProposalNotFoundError):
            api.read_proposal(operator, job_id)
        status, pending = api.analyze(operator, job_id)
        assert status == 201
        rejected = api.decide(operator, job_id, {
            "proposal_id": pending["proposal_id"], "decision": "reject", "comment": "Проверю вручную",
        })
        assert rejected[1]["status"] == "REJECTED"
    with running():
        assert migrate_database(url) == []
        restarted = BookingAPI(url)
        assert restarted.read_proposal(operator, job_id) == rejected
        assert restarted.read("alice", job_id) == (200, job)
        assert restarted.read("alice", job_id, result=True) == before


def test_readiness_recovers_without_app_restart(cluster):
    url, running = cluster
    api = BookingAPI(url, clock=CLOCK)
    with serve(api) as port:
        def probe(stage, expected):
            live = get(port, "/live")
            ready = get(port, "/ready")
            print(stage, "port", port, "/live", live, "/ready", ready)
            assert live == (200, {"status": "alive"})
            assert ready == expected

        with running():
            migrate_database(url)
            probe("started", (200, {"status": "ready"}))
        probe("stopped", (503, {"status": "not_ready"}))
        with running():
            probe("restarted", (200, {"status": "ready"}))
            assert api.create("alice", "student", "after-restart", BODY)[0] == 201
