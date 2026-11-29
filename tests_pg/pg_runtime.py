"""Disposable real PostgreSQL on loopback TCP, including hosts without Unix sockets."""
from contextlib import contextmanager
from pathlib import Path
import socket
import tempfile


@contextmanager
def temporary_postgres():
    import pgserver

    # The package supplies PostgreSQL binaries, not a database simulation. Use
    # loopback only; never expose the test cluster on an external interface.
    with tempfile.TemporaryDirectory(prefix="buyermcp_pg_") as directory:
        data = Path(directory) / "data"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        pgserver.initdb(["--auth=trust", "--encoding=UTF8", "-U", "postgres"],
                        pgdata=data, timeout=30)
        started = False
        try:
            pgserver.pg_ctl(["-w", "-t", "15", "-l", str(Path(directory) / "postgres.log"),
                             "-o", f"-h 127.0.0.1 -p {port} -k ''", "start"],
                            pgdata=data, timeout=20)
            started = True
            yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
        finally:
            if started:
                pgserver.pg_ctl(["-w", "-m", "fast", "stop"], pgdata=data, timeout=20)
