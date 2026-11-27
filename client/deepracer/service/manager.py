import os
import time
import atexit
import socket
import threading

from loguru import logger

from deepracer.service.identity import (
    Identity, current_user, free_env_id, fingerprint, claim_slot, release_slot,
)
from deepracer.service.spec import SimSpec, DEFAULT_IMAGE
from deepracer.service.backends import SimBackend, SimHandle, detect_backend


DEFAULT_MAX_ENVS: int=int(os.environ.get('DEEPRACER_MAX_ENVS', '4'))
# Generous readiness budget: the real sim takes ~1 min to boot; fake-sim is instant.
DEFAULT_READY_TIMEOUT: float=float(os.environ.get('DEEPRACER_READY_TIMEOUT', '300'))
# The sim exits non-zero with this line on genuine launch death (simapp 93443ac).
FATAL_MARKER: str='FATAL:'
# gym_agent.py prints this once its ZMQ server has bound (readiness for OCI, where
# the docker/podman userland proxy makes a bare TCP probe answer too early).
READY_MARKER: str='Waiting for gym client'


def _tcp_open(host: str, port: int, timeout: float=0.5) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(timeout)
        try:
            probe.connect((host, port))
            return True
        except OSError:
            return False


def _zmq_reserves(port: int, timeout: float=5.0) -> bool:
    '''True if a ZMQ gym server is live on the port and re-serves a fresh client
    (sends an observation in response to a `ready`). Used before re-attaching to
    a warm-pooled container so a sim that did not survive the previous client's
    disconnect degrades to a fresh start instead of hanging. A bare TCP probe is
    not enough under Docker/Podman (the userland proxy answers even when the app
    is dead).'''
    try:
        import zmq
        import msgpack
    except Exception:
        return _tcp_open('127.0.0.1', port)      # no zmq here; best-effort
    ctx: zmq.Context = zmq.Context.instance()
    sock = ctx.socket(zmq.REQ)
    sock.setsockopt(zmq.LINGER, 0)
    sock.setsockopt(zmq.RCVTIMEO, int(timeout * 1000))
    sock.setsockopt(zmq.SNDTIMEO, int(timeout * 1000))
    sock.connect(f'tcp://127.0.0.1:{port}')
    try:
        sock.send(msgpack.packb({'ready': 1}))
        sock.recv()                              # any reply => server re-served
        return True
    except Exception:
        return False
    finally:
        sock.close()


def _tail(text: str, lines: int=25) -> str:
    return '\n'.join(text.splitlines()[-lines:])


class SimulationManager:
    '''Owns the container lifecycle for this process. acquire() re-attaches a
    matching warm container from this process's in-process idle pool if one
    exists, else starts fresh. release() stops+removes by default, or returns the
    container to the idle pool for same-process reuse when keep_warm=True. Warm
    containers do not survive process exit and are never shared across processes;
    concurrent processes stay isolated by claiming their slot (claim_slot) on top
    of free_env_id's port probe.'''

    _instance: 'SimulationManager | None'=None
    _instance_lock = threading.Lock()

    def __init__(
            self,
            backend: SimBackend | None=None,
            max_envs: int=DEFAULT_MAX_ENVS,
            user: str | None=None,
            ready_timeout: float=DEFAULT_READY_TIMEOUT,
        ):
        self.backend = backend or detect_backend()
        self.max_envs = max_envs
        self.user = user or current_user()
        self.ready_timeout = ready_timeout
        self._live: dict[str, SimHandle]={}                 # name -> busy handle we own
        self._idle: dict[str, list[SimHandle]]={}           # fingerprint -> idle handles
        self._claims: dict[int, int]={}                     # env_id -> slot claim
        self._lock = threading.RLock()
        atexit.register(self.shutdown_all)
        self._warn_existing()

    def _warn_existing(self) -> None:
        '''One-shot hint at startup: pre-existing managed containers are almost
        always leftovers from a session that was killed ungracefully (a normal
        exit reaps them via shutdown_all). Purely informational — we do not touch
        them; the user decides whether to interrupt and run the cleaner.'''
        try:
            existing = self.backend.managed_containers()
        except Exception:
            return
        if existing:
            preview = ', '.join(existing[:4]) + ('…' if len(existing) > 4 else '')
            logger.warning(
                f'Found {len(existing)} managed DeepRacer container(s) already '
                f'on this host ({preview}). Any left by a killed/interrupted '
                f'session are stale — run `python -m deepracer.clean` to '
                f'reclaim their resources.'
            )

    @classmethod
    def instance(cls, **kwargs) -> 'SimulationManager':
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls(**kwargs)
            return cls._instance

    # -- internal helpers -----------------------------------------------------
    def _taken_env_ids(self) -> set[int]:
        ids = {h.env_id for h in self._live.values()}
        for handles in self._idle.values():
            ids |= {h.env_id for h in handles}
        return ids

    def _free_identity(self) -> Identity:
        '''A free slot that this process now holds the claim on.'''
        taken = self._taken_env_ids()
        while True:
            identity = free_env_id(self.user, self.max_envs, taken)
            claim = claim_slot(identity)
            if claim is not None:
                self._claims[identity.env_id] = claim
                return identity
            taken.add(identity.env_id)      # another process is starting there

    def _unclaim(self, env_id: int) -> None:
        with self._lock:
            claim = self._claims.pop(env_id, None)
        if claim is not None:
            release_slot(claim)

    def _stop(self, handle: SimHandle) -> None:
        '''Stop a simulator and give its slot back.'''
        try:
            self.backend.stop(handle)
        finally:
            self._unclaim(handle.env_id)

    def _take_idle(self, fp: str) -> SimHandle | None:
        '''Pop a live warm container for this fingerprint from this process's
        in-process idle pool, dropping any that have died. Warm reuse is
        same-process only; an empty pool (or a fresh process) falls through to a
        fresh start.'''
        pool = self._idle.get(fp, [])
        while pool:
            handle = pool.pop()
            # Resume the frozen container before probing it: a paused sim's ZMQ
            # server cannot answer _zmq_reserves while its processes are stopped.
            try:
                self.backend.unpause(handle)
            except Exception:
                pass
            if self.backend.is_alive(handle) and _zmq_reserves(handle.port):
                self._live[handle.name] = handle
                logger.info(f'[warm] re-attached {handle.name} (fp {fp})')
                return handle
            self._stop(handle)             # dead or won't re-serve; reap
        return None

    def _reap_one_idle(self) -> bool:
        for fp, handles in self._idle.items():
            if handles:
                self._stop(handles.pop())
                return True
        return False

    def _is_ready(self, handle: SimHandle, logs: str) -> bool:
        '''Ready signal, per backend. OCI: the server's bound marker in the logs
        (a bare TCP probe answers via the proxy before the app binds). Apptainer:
        a direct TCP probe (no proxy, binds the host port).'''
        if self.backend.readiness == 'logs':
            return READY_MARKER in logs
        return _tcp_open('127.0.0.1', handle.port)

    def _wait_ready(self, handle: SimHandle) -> None:
        deadline = time.time() + self.ready_timeout
        while time.time() < deadline:
            logs = self.backend.logs(handle)
            alive = self.backend.is_alive(handle)
            fatal = [l for l in logs.splitlines() if FATAL_MARKER in l]
            if fatal or not alive:
                self._force_stop(handle)
                raise RuntimeError(
                    f'Simulation {handle.name} exited during startup.\n'
                    + ('\n'.join(fatal) if fatal else _tail(logs))
                )
            if self._is_ready(handle, logs):
                return
            time.sleep(0.5)
        logs = self.backend.logs(handle)
        self._force_stop(handle)
        raise TimeoutError(
            f'Simulation {handle.name} not ready in {self.ready_timeout:.0f}s.\n'
            + _tail(logs)
        )

    def _force_stop(self, handle: SimHandle) -> None:
        with self._lock:
            self._live.pop(handle.name, None)
        try:
            self._stop(handle)
        except Exception:
            pass

    # -- public API -----------------------------------------------------------
    def acquire(
            self,
            *,
            agent_config: dict,
            track_config: dict,
            image: str=DEFAULT_IMAGE,
            cpus: float=3.0,
            memory: str='6g',
            evaluation: bool=False,
            world_name: str | None=None,
        ) -> SimHandle:
        fp = fingerprint(image, agent_config, track_config, evaluation, world_name)
        with self._lock:
            warm = self._take_idle(fp)
            if warm is not None:
                return warm
            try:
                identity = self._free_identity()
            except RuntimeError:
                if not self._reap_one_idle():
                    raise
                identity = self._free_identity()
            spec = SimSpec(
                identity=identity, agent_config=agent_config, track_config=track_config,
                image=image, cpus=cpus, memory=memory, evaluation=evaluation,
                world_name=world_name,
            )
            try:
                handle = self.backend.start(spec)
            except BaseException:
                self._unclaim(identity.env_id)
                raise
            self._live[handle.name] = handle
        self._wait_ready(handle)
        return handle

    def release(self, handle: SimHandle, keep_warm: bool=False) -> None:
        with self._lock:
            self._live.pop(handle.name, None)
            if keep_warm and self.backend.is_alive(handle):
                self._idle.setdefault(handle.fingerprint, []).append(handle)
                # Freeze it while parked so it stops burning the CPU. Best-effort:
                # a failed pause just degrades to the old always-running behavior.
                try:
                    self.backend.pause(handle)
                except Exception:
                    pass
                logger.info(f'[warm] kept {handle.name} warm+paused (fp {handle.fingerprint})')
                return
        try:
            self._stop(handle)
        except Exception:
            pass

    def shutdown_all(self) -> None:
        '''Stop every container this process owns — live and warm-pooled alike.
        Runs on interpreter exit (atexit) and via deepracer.shutdown_all().
        Warm containers do not survive process exit (no cross-process reuse).'''
        with self._lock:
            handles = list(self._live.values())
            for pool in self._idle.values():
                handles.extend(pool)
            self._idle.clear()
            self._live.clear()
        for handle in handles:
            try:
                self._stop(handle)
            except Exception:
                pass
