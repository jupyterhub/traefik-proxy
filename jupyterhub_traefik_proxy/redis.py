"""Redis backend"""

import asyncio
from functools import partial
from typing import Any as TypingAny
from typing import List as TypingList
from typing import Tuple
from urllib import parse

from traitlets import Any, Bunch, Dict, List, TraitError, Unicode, default, validate

from .kv_proxy import TKvProxy
from .traefik_utils import deep_merge


def _sentinel_address(endpoint: str) -> Tuple[str, int]:
    try:
        url = parse.urlsplit(f"//{endpoint}")
        if (
            not url.hostname
            or not url.port
            or url.username is not None
            or url.path
            or url.query
            or url.fragment
            or any(character.isspace() for character in endpoint)
        ):
            raise ValueError
        return url.hostname, url.port
    except ValueError as error:
        raise TraitError(
            "redis_sentinel_hosts must contain host:port entries "
            "(use [IPv6]:port for IPv6)."
        ) from error


class TraefikRedisProxy(TKvProxy):
    """JupyterHub Proxy implementation using traefik and redis"""

    provider_name = "redis"

    redis_url = Unicode(
        'redis://localhost:6379', config=True, help="""The URL for the redis endpoint"""
    )
    redis_username = Unicode(config=True, help="The redis username")
    redis_password = Unicode(config=True, help="The redis password")

    redis_sentinel_hosts = List(
        Unicode(),
        config=True,
        help="Sentinel host:port endpoints. Use [IPv6]:port for IPv6. An empty list uses redis_url.",
    )
    redis_sentinel_master = Unicode(
        "mymaster", config=True, help="The master service name monitored by Sentinel."
    )
    redis_sentinel_password = Unicode(
        config=True,
        help="The Sentinel password. If empty, use redis_password.",
    )

    @validate("redis_sentinel_hosts")
    def _validate_sentinel_hosts(self, proposal: Bunch) -> TypingList[str]:
        for endpoint in proposal.value:
            _sentinel_address(endpoint)
        return proposal.value

    redis_client_kwargs = Dict(
        config=True,
        help="Additional keyword arguments to pass through to the `redis.asyncio.Redis` constructor",
    )

    redis = Any()
    _redis_sentinel = Any()

    @default("redis")
    def _connect_redis(self) -> TypingAny:
        try:
            from redis.asyncio import Redis
        except ImportError:
            raise ImportError(
                "Please install `redis` package to use traefik-proxy with redis"
            )

        url = parse.urlparse(self.redis_url)
        if url.port:
            port = url.port
        else:
            # default port
            port = 6379
        kwargs = dict(
            host=url.hostname,
            port=port,
            decode_responses=True,
        )
        if not any(key.startswith('retry') for key in self.redis_client_kwargs):
            # default retry configuration, if no retry configuration provided

            from redis.asyncio.retry import Retry
            from redis.backoff import ExponentialBackoff
            from redis.exceptions import BusyLoadingError, ConnectionError, TimeoutError

            # Sentinel retries must outlast master failure detection and election.
            # Direct Redis keeps its existing restart retry policy.
            retries = 30 if self.redis_sentinel_hosts else 15
            kwargs["retry"] = Retry(ExponentialBackoff(cap=5), retries)
            kwargs["retry_on_error"] = [BusyLoadingError, ConnectionError, TimeoutError]
        if self.redis_sentinel_hosts:
            # Bound each attempt to connect to a failed master.
            kwargs["socket_connect_timeout"] = 5
        if self.redis_password:
            kwargs["password"] = self.redis_password
        if self.redis_username:
            kwargs["username"] = self.redis_username
        kwargs.update(self.redis_client_kwargs)
        if self.redis_sentinel_hosts:
            from redis.asyncio import Sentinel
            from redis.asyncio.retry import Retry
            from redis.backoff import ExponentialBackoff

            # Discovery has separate credentials and bounded I/O. Do not apply
            # master retries here: an unavailable Sentinel must not block peers.
            self._redis_sentinel = Sentinel(
                [_sentinel_address(endpoint) for endpoint in self.redis_sentinel_hosts],
                sentinel_kwargs={
                    "password": self.redis_sentinel_password
                    or self.redis_password
                    or None,
                    "socket_connect_timeout": 5,
                    "socket_timeout": 5,
                    "retry": Retry(ExponentialBackoff(), 0),
                },
            )
            kwargs.pop("host", None)
            kwargs.pop("port", None)
            return self._redis_sentinel.master_for(self.redis_sentinel_master, **kwargs)
        return Redis(**kwargs)

    async def _cleanup(self) -> None:
        f = super()._cleanup()
        if f is not None:
            await f
        clients = []
        # Do not construct a client just to clean it up after failed startup.
        if "redis" in self._trait_values:
            clients.append(self.redis)
        if self._redis_sentinel is not None:
            clients.extend(self._redis_sentinel.sentinels)
        await asyncio.gather(
            *(
                client.aclose() if hasattr(client, "aclose") else client.close()
                for client in clients
            )
        )

    def _setup_traefik_static_config(self):
        self.log.debug("Setting up the redis provider in the traefik static config")
        url = parse.urlparse(self.redis_url)
        redis_config = {
            "endpoints": self.redis_sentinel_hosts or [url.netloc],
            "rootKey": self.kv_traefik_prefix,
        }
        if self.redis_sentinel_hosts or "db" in self.redis_client_kwargs:
            redis_config["db"] = self.redis_client_kwargs.get("db", 0)
        if self.redis_username:
            redis_config["username"] = self.redis_username
        if self.redis_password:
            redis_config["password"] = self.redis_password
        if self.redis_sentinel_hosts:
            redis_config["sentinel"] = {"masterName": self.redis_sentinel_master}
            sentinel_password = self.redis_sentinel_password or self.redis_password
            if sentinel_password:
                redis_config["sentinel"]["password"] = sentinel_password

        self.static_config = deep_merge(
            self.static_config, {"providers": {"redis": redis_config}}
        )
        return super()._setup_traefik_static_config()

    async def _kv_atomic_set(self, to_set: dict):
        """Set a collection of keys and values

        Should be done atomically (i.e. in a transaction),
        setting nothing on failure.

        Args:

        to_set (dict): key/value pairs to set
            Will always be a flattened dict
            of single key-value pairs,
            not a nested structure.
        """
        self.log.debug("Setting redis keys %s", to_set.keys())
        await self.redis.mset(to_set)

    _delete_script = Any()

    @default("_delete_script")
    def _register_delete_script(self):
        """Register LUA script for deleting all keys matching in a prefix

        Doing the scan & delete from Python is _extremely_ slow
        for some reason
        """
        _delete_lua = """
        local all_keys = {};
        local cursor = "0";
        repeat
            local result = redis.call("SCAN", cursor, "match", ARGV[1], "count", ARGV[2])
            cursor = result[1];
            for i, key in ipairs(result[2]) do
                table.insert(all_keys, key);
            end
        until cursor == "0"
        for i, key in ipairs(all_keys) do
            redis.call("DEL", key);
        end
        return #all_keys;
        """
        return self.redis.register_script(_delete_lua)

    async def _kv_atomic_delete(self, *keys):
        """Delete one or more keys

        If a key ends with `self.kv_separator`, it should be a recursive delete
        """

        to_delete = []

        futures = []
        for key in keys:
            if key.endswith(self.kv_separator):
                prefix = key + "*"
                self.log.debug("Deleting redis tree %s", prefix)
                f = asyncio.ensure_future(self._delete_script(args=[prefix, 100]))

                def _log_delete(_prefix, f):
                    self.log.debug("Deleted %i keys in %s", f.result(), _prefix)

                f.add_done_callback(partial(_log_delete, prefix))
                futures.append(f)
            else:
                to_delete.append(key)

        if to_delete:
            self.log.debug("Deleting redis keys %s", to_delete)
            futures.append(self.redis.delete(*to_delete))

        await asyncio.gather(*futures)

    async def _kv_get_tree(self, prefix):
        """Return all data under prefix as a dict"""
        if not prefix.endswith(self.kv_separator):
            prefix = prefix + self.kv_separator

        keys = []
        # is there a possibility this could get too big?
        # should we batch?
        async for key in self.redis.scan_iter(match=prefix + "*"):
            keys.append(key)
        self.log.debug("Getting redis keys %s", keys)
        values = list(await self.redis.mget(keys))
        kv_list = zip(keys, values)
        return self.unflatten_dict_from_kv(kv_list, root_key=prefix)
