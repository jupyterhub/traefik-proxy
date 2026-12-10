import asyncio
import logging
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml
from redis.asyncio import Redis
from redis.asyncio.sentinel import MasterNotFoundError, SentinelConnectionPool
from redis.exceptions import BusyLoadingError, ConnectionError, TimeoutError
from traitlets import TraitError

from jupyterhub_traefik_proxy.redis import TraefikRedisProxy

from . import conftest


@pytest.mark.parametrize(
    "endpoints,password,sentinel_password,username,master,client_kwargs,override_password",
    [
        (["redis:26379"], "redis-secret", "", "", "mymaster", {}, ""),
        (
            ["redis:26379", "[::1]:26380"],
            "redis-secret",
            "sentinel-secret",
            "hub",
            "other-master",
            {},
            "",
        ),
        (["redis:26379"], "", "", "", "mymaster", {}, ""),
        (
            ["redis:26379"],
            "",
            "sentinel-secret",
            "",
            "mymaster",
            {"db": 2, "retry_on_error": [], "socket_connect_timeout": 1},
            "",
        ),
        ([], "redis-secret", "", "hub", "mymaster", {}, ""),
        ([], "", "", "", "mymaster", {"db": 3}, ""),
        (
            ["redis:26379"],
            "s3cret",
            "s3cret-sentinel",
            "",
            "mymaster",
            {},
            "override-secret",
        ),
    ],
)
async def test_redis_configuration(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    endpoints: List[str],
    password: str,
    sentinel_password: str,
    username: str,
    master: str,
    client_kwargs: Dict[str, Any],
    override_password: str,
) -> None:
    """Check real client options and the written provider config without opening connections."""
    config_file = tmp_path / "traefik.yaml"
    proxy = TraefikRedisProxy(
        should_start=True,
        redis_url="redis://direct:6380",
        redis_sentinel_hosts=endpoints,
        redis_sentinel_master=master,
        redis_password=password,
        redis_sentinel_password=sentinel_password,
        redis_username=username,
        redis_client_kwargs=client_kwargs,
        extra_static_config=(
            {"providers": {"redis": {"password": override_password}}}
            if override_password
            else {}
        ),
        static_config_file=str(config_file),
    )
    try:
        # User options and Redis credentials belong to the master pool.
        client = proxy.redis
        assert isinstance(client, Redis)
        pool = client.connection_pool
        kwargs = pool.connection_kwargs
        assert (kwargs.get("password") or "") == password
        assert (kwargs.get("username") or "") == username
        assert kwargs["decode_responses"] is True
        for key, value in client_kwargs.items():
            assert kwargs[key] == value
        if not any(key.startswith("retry") for key in client_kwargs):
            assert kwargs["retry_on_error"] == [
                BusyLoadingError,
                ConnectionError,
                TimeoutError,
            ]
            retry = kwargs["retry"]
            assert retry._retries == (30 if endpoints else 15)
            if endpoints:
                # The retry sleep exceeds a 60-second failure detection window.
                assert sum(retry._backoff.compute(i) for i in range(1, 31)) > 90

        # Sentinel credentials are independent; discovery has bounded I/O.
        if endpoints:
            assert isinstance(pool, SentinelConnectionPool)
            assert pool.is_master
            assert pool.service_name == master
            assert kwargs["socket_connect_timeout"] == client_kwargs.get(
                "socket_connect_timeout", 5
            )
            sentinel_clients = pool.sentinel_manager.sentinels
            addresses = [
                (
                    sentinel.connection_pool.connection_kwargs["host"],
                    sentinel.connection_pool.connection_kwargs["port"],
                )
                for sentinel in sentinel_clients
            ]
            assert addresses == (
                [("redis", 26379), ("::1", 26380)]
                if len(endpoints) == 2
                else [("redis", 26379)]
            )
            for sentinel in sentinel_clients:
                options = sentinel.connection_pool.connection_kwargs
                assert (options.get("password") or "") == (
                    sentinel_password or password
                )
                assert not options.get("username")
                assert options["socket_connect_timeout"] == 5
                assert options["socket_timeout"] == 5
                assert options["retry"]._retries == 0
        else:
            assert not isinstance(pool, SentinelConnectionPool)
            assert (kwargs["host"], kwargs["port"]) == ("direct", 6380)
            assert proxy._redis_sentinel is None

        # Traefik reads the same database; direct defaults keep their old shape.
        with caplog.at_level(logging.INFO, logger=proxy.log.name):
            await proxy._setup_traefik_static_config()
        config = yaml.safe_load(config_file.read_text())
        expected: Dict[str, Any] = {
            "endpoints": endpoints or ["direct:6380"],
            "rootKey": proxy.kv_traefik_prefix,
        }
        if endpoints or "db" in client_kwargs:
            expected["db"] = client_kwargs.get("db", 0)
        if password or override_password:
            expected["password"] = override_password or password
        if username:
            expected["username"] = username
        if endpoints:
            expected["sentinel"] = {"masterName": master}
            if sentinel_password or password:
                expected["sentinel"]["password"] = sentinel_password or password
        assert config["providers"]["redis"] == expected

        # Log only the path, including when extra_static_config supplies a secret.
        assert f"Writing traefik static config: {config_file}" in caplog.text
        for secret in (password, sentinel_password, override_password):
            if secret:
                assert secret not in caplog.text
    finally:
        await proxy._cleanup()


@pytest.mark.parametrize(
    "endpoint",
    [
        "redis",
        "redis:abc",
        "redis:0",
        "redis:65536",
        ":26379",
        "redis:26379/path",
        "user@redis:26379",
        "redis:26379?q=1",
        "redis:26379#fragment",
        "::1:26379",
        "[::1",
        " redis:26379",
        "redis:26379\n",
        "redis:26379/",
    ],
)
def test_redis_invalid_sentinel_endpoint(endpoint: str) -> None:
    with pytest.raises(TraitError, match="redis_sentinel_hosts must contain host:port"):
        TraefikRedisProxy(should_start=True, redis_sentinel_hosts=[endpoint])


async def test_redis_sentinel_discovery_timeout(tmp_path: Path) -> None:
    writers = []

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # Accept TCP connections but never answer Redis commands.
        writers.append(writer)

    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    proxy = TraefikRedisProxy(
        should_start=True,
        redis_sentinel_hosts=[f"127.0.0.1:{port}"],
        static_config_file=str(tmp_path / "traefik.yaml"),
    )
    try:
        # With no discovery timeout this ends with asyncio.TimeoutError instead.
        with pytest.raises(MasterNotFoundError):
            await asyncio.wait_for(
                proxy.redis.connection_pool.sentinel_manager.discover_master(
                    "mymaster"
                ),
                timeout=7,
            )
    finally:
        await proxy._cleanup()
        server.close()
        for writer in writers:
            writer.close()
            await writer.wait_closed()
        # Python 3.12+ waits here until accepted connections close.
        await server.wait_closed()


def _unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def redis_sentinel_cluster(tmp_path):
    if not shutil.which("redis-server"):
        pytest.skip("redis-server is required for the Sentinel integration test")
    master_port, replica_port, sentinel_port = (_unused_port() for _ in range(3))
    password = "redis-test-password"
    sentinel_password = "sentinel-test-password"
    processes = []
    logs = []
    clients = []
    try:
        for name, port in (("master", master_port), ("replica", replica_port)):
            directory = tmp_path / name
            directory.mkdir()
            config = directory / "redis.conf"
            lines = [
                "bind 127.0.0.1",
                f"port {port}",
                f"dir {directory}",
                'save ""',
                "appendonly no",
                f"requirepass {password}",
                f"masterauth {password}",
                # Traefik enables keyspace events only on the master it first
                # connects to, so a promoted replica needs them preconfigured.
                "notify-keyspace-events KEA",
            ]
            if name == "replica":
                lines.append(f"replicaof 127.0.0.1 {master_port}")
            config.write_text("\n".join(lines) + "\n")
            log = (directory / "redis.log").open("w")
            logs.append(log)
            processes.append(
                subprocess.Popen(["redis-server", str(config)], stdout=log, stderr=log)
            )
            clients.append(
                Redis(
                    host="127.0.0.1",
                    port=port,
                    password=password,
                    decode_responses=True,
                )
            )

        async def ready() -> bool:
            try:
                return all([await client.ping() for client in clients])
            except ConnectionError:
                return False

        await conftest.exponential_backoff(ready, "Redis nodes not ready", timeout=10)
        config = tmp_path / "sentinel.conf"
        config.write_text(
            f"bind 127.0.0.1\nport {sentinel_port}\n"
            f"requirepass {sentinel_password}\n"
            f"sentinel monitor mymaster 127.0.0.1 {master_port} 1\n"
            f"sentinel auth-pass mymaster {password}\n"
            "sentinel down-after-milliseconds mymaster 1000\n"
            "sentinel failover-timeout mymaster 5000\n"
        )
        log = (tmp_path / "sentinel.log").open("w")
        logs.append(log)
        processes.append(
            subprocess.Popen(
                ["redis-server", str(config), "--sentinel"], stdout=log, stderr=log
            )
        )
        sentinel = Redis(
            host="127.0.0.1",
            port=sentinel_port,
            password=sentinel_password,
            decode_responses=True,
        )
        clients.append(sentinel)

        async def replicated() -> bool:
            try:
                replica_info = await clients[1].info("replication")
                return replica_info["master_link_status"] == "up" and bool(
                    await sentinel.sentinel_slaves("mymaster")
                )
            except ConnectionError:
                return False

        await conftest.exponential_backoff(replicated, "Replica not ready", timeout=20)
        yield sentinel_port, master_port, replica_port, password, sentinel_password, sentinel, clients[
            0
        ]
    finally:
        await asyncio.gather(
            *(
                client.aclose() if hasattr(client, "aclose") else client.close()
                for client in clients
            )
        )
        for process in reversed(processes):
            conftest.terminate_process(process)
        for log in logs:
            log.close()


async def test_redis_sentinel_routes_and_failover(
    redis_sentinel_cluster, tmp_path: Path
) -> None:
    """Check real Traefik route persistence and writes after Sentinel promotes a replica."""
    if not shutil.which("traefik"):
        pytest.skip("traefik is required for the Sentinel integration test")
    (
        sentinel_port,
        master_port,
        replica_port,
        password,
        sentinel_password,
        sentinel,
        old_master,
    ) = redis_sentinel_cluster
    options = dict(
        should_start=True,
        redis_sentinel_hosts=[f"127.0.0.1:{sentinel_port}"],
        redis_username="default",
        redis_password=password,
        redis_sentinel_password=sentinel_password,
        redis_client_kwargs={"db": 2},
        public_url=f"http://127.0.0.1:{_unused_port()}",
        traefik_api_url=f"http://127.0.0.1:{_unused_port()}",
        traefik_api_username="test",
        traefik_api_password="test",
        static_config_file=str(tmp_path / "traefik.yaml"),
    )
    proxy = TraefikRedisProxy(**options)
    observer = None
    started = False
    try:
        # Traefik must accept the generated Sentinel provider and see route writes.
        await proxy.start()
        started = True
        await proxy.add_route("/before/", "http://127.0.0.1:9999", {"user": "before"})
        assert await proxy.redis.connection_pool.get_master_address() == (
            "127.0.0.1",
            master_port,
        )
        assert await proxy.redis.wait(1, 5000) == 1
        observer = TraefikRedisProxy(
            **dict(options, static_config_file=str(tmp_path / "observer.yaml"))
        )
        await observer._setup_traefik_static_config()
        assert (await observer.get_all_routes())["/before/"]["data"] == {
            "user": "before"
        }

        # Wait for an explicit election, then write through the existing master pool.
        await sentinel.sentinel_failover("mymaster")

        async def promoted() -> bool:
            state = await sentinel.sentinel_master("mymaster")
            old_info = await old_master.info("replication")
            # Sentinel announces promotion before demotion finishes. Writes to
            # the old master during this window can be lost by Redis itself.
            return (
                int(state["port"]) == replica_port
                and old_info["role"] == "slave"
                and old_info["master_link_status"] == "up"
            )

        await conftest.exponential_backoff(
            promoted, "Sentinel did not fail over", timeout=20
        )
        await proxy.add_route("/after/", "http://127.0.0.1:9999", {"user": "after"})
        assert await proxy.redis.connection_pool.get_master_address() == (
            "127.0.0.1",
            replica_port,
        )
        routes = await observer.get_all_routes()
        assert routes["/before/"]["data"] == {"user": "before"}
        assert routes["/after/"]["data"] == {"user": "after"}
        await proxy.delete_route("/before/")
        assert "/before/" not in await observer.get_all_routes()
    finally:
        if observer is not None:
            await observer._cleanup()
        if started:
            await proxy.stop()
        else:
            if proxy.traefik_process is not None:
                proxy._stop_traefik()
            await proxy._cleanup()
