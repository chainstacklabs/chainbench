"""Random number generation for Chainbench.

Every simulated user owns its own :class:`UserRandom` (``self.rng``). Its seed is derived from the run seed,
the worker's position in the order Locust hands out users, the user class and the order in which users of
that class were spawned on the worker. So:

* different users and different workers pick different request parameters, and
* runs with the same ``--seed``, user count and worker count send the same parameter sequences per user.

Locust picks each user's next task with the process-wide ``random`` module, which interleaves users in
timing-dependent order. :func:`install_task_picker` makes it use a generator owned by each user instead.

The run seed comes from ``--seed`` and defaults to :data:`DEFAULT_SEED`, so runs are comparable unless a
different seed is chosen.
"""

import hashlib
import itertools
import logging
import sys
import typing as t
import weakref
from collections import defaultdict
from random import Random

logger = logging.getLogger(__name__)

DEFAULT_SEED = 42

_run_seed: int = DEFAULT_SEED
# This worker's position in the order the Locust master dispatches users, sent by the master with the test data
_worker_rank: int | None = None
_user_counters: defaultdict[str, itertools.count] = defaultdict(itertools.count)


def derive_seed(base: int, *parts: str | int) -> int:
    """Derive a stable 64-bit seed from a base seed and any number of labels.

    Uses a cryptographic hash rather than ``hash()`` so the result does not change between processes
    or Python versions.
    """
    key = ":".join([str(base), *(str(part) for part in parts)])
    return int.from_bytes(hashlib.blake2b(key.encode(), digest_size=8).digest(), "big")


def set_run_seed(seed: int | None) -> int:
    """Set the run seed for this process; None means :data:`DEFAULT_SEED`. Returns the seed in use."""
    global _run_seed
    _run_seed = seed if seed is not None else DEFAULT_SEED
    return _run_seed


def get_run_seed() -> int:
    return _run_seed


def set_worker_rank(rank: int | None) -> None:
    global _worker_rank
    _worker_rank = rank


def get_worker_rank(environment: t.Any = None) -> int:
    """This worker's dispatch rank, falling back to Locust's worker index (0 when running without workers)."""
    if _worker_rank is not None:
        return _worker_rank
    runner = getattr(environment, "runner", None)
    return getattr(runner, "worker_index", 0)


def reset_for_new_test() -> None:
    """Start user numbering again and reseed legacy generators, so a new test replays like the first one."""
    _user_counters.clear()
    for manager in list(_managers):
        manager.reseed_all()


class _RandomAttribute:
    """Value of ``rng.random`` on a :class:`UserRandom`.

    Calling it returns a float like :meth:`random.Random.random`. Attribute access goes to the generator,
    so code written for the old ``RNG`` class (``rng.random.randint(...)``) keeps working.
    """

    __slots__ = ("_owner",)

    def __init__(self, owner: Random) -> None:
        self._owner = owner

    def __call__(self) -> float:
        return Random.random(self._owner)

    def __getattr__(self, name: str) -> t.Any:
        # Not for _owner itself (unset while copy or pickle rebuild the object) or dunders, which would recurse
        if name == "_owner" or name.startswith("__"):
            raise AttributeError(name)
        return getattr(self._owner, name)


class UserRandom(Random):
    """Per-user random number generator, available in users as ``self.rng``."""

    # On Python 3.10, Random.__new__ accepts only the seed, so it must not see the name
    def __new__(cls, seed: int = 0, name: str = "user") -> "UserRandom":
        return super().__new__(cls, seed)  # type: ignore[call-arg]  # typeshed omits Random.__new__

    def __init__(self, seed: int = 0, name: str = "user"):
        super().__init__(seed)
        self.initial_seed = seed
        self.name = name
        # Locust's task choice for this user (see install_task_picker), kept apart from the parameter stream
        self.task_picker = Random(derive_seed(seed, "tasks"))
        self._named: dict[str | None, RNG] = {}
        # An instance attribute, so Random's own methods still call the float method through it
        setattr(self, "random", _RandomAttribute(self))

    # Keep the seed, name and task picker through copy and pickle; Random's own versions keep only the main state
    def __reduce__(self) -> tuple[t.Any, ...]:
        return type(self), (self.initial_seed, self.name), self.__getstate__()

    def __getstate__(self) -> tuple[t.Any, ...]:
        return Random.getstate(self), self.task_picker.getstate(), self._named

    def __setstate__(self, state: tuple[t.Any, ...]) -> None:
        Random.setstate(self, state[0])
        self.task_picker.setstate(state[1])
        self._named = state[2]

    @classmethod
    def for_new_user(cls, user: t.Any) -> "UserRandom":
        """Create the generator for the next user of this class spawned on this worker."""
        class_name = type(user).__name__
        rank = get_worker_rank(getattr(user, "environment", None))
        index = next(_user_counters[class_name])
        return cls(derive_seed(get_run_seed(), "user", rank, class_name, index), f"{class_name}-{rank}-{index}")

    def get_rng(self, name: str | None = None, seed: int | None = None) -> "RNG":
        """Deprecated: use ``self.rng`` directly, it is a :class:`random.Random`.

        Without arguments returns an :class:`RNG` that draws from this generator, so ``.seed`` is still the int
        seed. With a name, returns a separate generator for that name, seeded from this user's seed, or from
        ``seed`` if given.
        """
        _warn_deprecated("self.rng.get_rng()", "use self.rng")
        if name is None and seed is None:
            if None not in self._named:
                self._named[None] = RNG(self.name, self.initial_seed, generator=self)
            return self._named[None]
        key = f"{name}:{seed}"
        if key not in self._named:
            self._named[key] = RNG(name or "user", seed if seed is not None else derive_seed(self.initial_seed, key))
        return self._named[key]


class RNG:
    """Deprecated: named generator returned by :func:`get_rng`, kept for custom profiles written for it.

    ``rng.random`` is the :class:`random.Random`; other attributes fall through to it, so an ``RNG`` also
    works where chainbench now expects a ``Random``.
    """

    def __init__(self, name: str, seed: int, generator: Random | None = None):
        self.name = name
        self.seed = seed
        self.random = generator if generator is not None else Random(seed)

    def __getattr__(self, item: str) -> t.Any:
        if item == "random" or item.startswith("__"):
            raise AttributeError(item)
        return getattr(self.random, item)


_warned: set[str] = set()


def _warn_deprecated(old: str, new: str) -> None:
    if old not in _warned:
        _warned.add(old)
        logger.warning(f"{old} is deprecated and will be removed in a future version, {new} instead")


class RNGManager:
    """Deprecated: generators for custom profiles that call :func:`get_rng`. Use the user's ``self.rng``."""

    def __init__(self, seed: int | None = None) -> None:
        # base seed instead of the run seed, as RNGManager(seed=...) allowed before
        self._seed = seed
        self._rngs: dict[str, RNG] = {}
        self._explicit_seed: dict[str, bool] = {}
        # So reset_for_new_test reseeds managers that custom profiles create too
        _managers.add(self)

    def _seed_for(self, name: str) -> int:
        # mixing in the worker rank makes workers pick different values, which the old fixed seed did not
        base = self._seed if self._seed is not None else get_run_seed()
        return derive_seed(base, "legacy", get_worker_rank(), name)

    def get_rng(self, name: str | None = None, seed: int | None = None) -> RNG:
        """Return the generator for ``name``, by default named after the calling function."""
        _warn_deprecated("chainbench.util.rng.get_rng()", "use the user's self.rng")
        return self._get(name if name is not None else sys._getframe(1).f_code.co_name, seed)

    def _get(self, name: str, seed: int | None = None) -> RNG:
        if name not in self._rngs:
            self._rngs[name] = RNG(name, seed if seed is not None else self._seed_for(name))
            self._explicit_seed[name] = seed is not None
        return self._rngs[name]

    def reseed_all(self) -> None:
        """Reseed generators created before the worker rank was known, e.g. at import time."""
        for name, rng in self._rngs.items():
            if not self._explicit_seed[name]:
                rng.seed = self._seed_for(name)
                rng.random.seed(rng.seed)


_managers: "weakref.WeakSet[RNGManager]" = weakref.WeakSet()
rng_manager = RNGManager()
get_rng = rng_manager.get_rng


class UserRngAttribute:
    """The ``rng`` attribute of chainbench users.

    On a user it is that user's :class:`UserRandom`. On the user class, where profiles written for the old API
    read ``EvmUser.rng.get_rng()``, it is the deprecated shared :data:`rng_manager`.
    """

    _key = "_chainbench_rng"

    @t.overload
    def __get__(self, obj: None, owner: type | None = None) -> RNGManager: ...

    @t.overload
    def __get__(self, obj: object, owner: type | None = None) -> UserRandom: ...

    def __get__(self, obj: object | None, owner: type | None = None) -> "UserRandom | RNGManager":
        if obj is None:
            return rng_manager
        try:
            return obj.__dict__[self._key]
        except KeyError:
            raise AttributeError("rng") from None

    def __set__(self, obj: object, value: UserRandom) -> None:
        obj.__dict__[self._key] = value


def warn_if_rng_overridden(user_class: type) -> None:
    """Warn once when a user class replaces ``rng``, e.g. with ``rng = RNGManager(seed=...)`` from the old API.

    Such a class attribute no longer controls the user's generator: each user gets a :class:`UserRandom` seeded
    from ``--seed``.
    """
    for klass in user_class.__mro__:
        value = klass.__dict__.get("rng")
        if isinstance(value, UserRngAttribute):
            return
        if value is not None:
            message = (
                f"{klass.__name__}.rng is ignored: each user's self.rng is seeded from --seed. Remove the attribute "
                "and use --seed to change the seed"
            )
            if message not in _warned:
                _warned.add(message)
                logger.warning(message)
            return


def default_rng() -> Random:
    """Generator for test data getters called without ``rng`` by custom profiles written for the old API."""
    _warn_deprecated("calling test data getters without rng", "pass the user's self.rng")
    return rng_manager._get("test_data").random


def install_task_picker() -> None:
    """Make Locust pick each user's next task with that user's own generator.

    Locust uses the process-wide ``random`` module, so the task sequence of a user depends on how its requests
    interleave with other users'. Users without a :class:`UserRandom` keep Locust's behaviour.
    """
    from locust.user.task import DefaultTaskSet, TaskSet

    if getattr(TaskSet.get_next_task, "_chainbench", False):
        return

    def picker_for(task_set: t.Any) -> Random | None:
        return getattr(getattr(task_set.user, "rng", None), "task_picker", None)

    original_task_set = TaskSet.get_next_task
    original_default = DefaultTaskSet.get_next_task

    def task_set_next(self: t.Any) -> t.Any:
        picker = picker_for(self)
        if picker is None or not self.tasks:
            return original_task_set(self)
        return picker.choice(self.tasks)

    def default_next(self: t.Any) -> t.Any:
        picker = picker_for(self)
        if picker is None or not self.user.tasks:
            return original_default(self)
        return picker.choice(self.user.tasks)

    setattr(task_set_next, "_chainbench", True)
    setattr(TaskSet, "get_next_task", task_set_next)
    setattr(DefaultTaskSet, "get_next_task", default_next)
