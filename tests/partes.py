"""Patch do mesmo nome em vários módulos de uma vez.

Os módulos grandes foram divididos em partes, e um nome que antes morava num módulo só (``IS_WINDOWS``,
``MEMORY``...) agora é usado em várias delas. ``patch_all`` troca o nome em todas pelo mesmo valor, como
o ``patch`` fazia quando era um módulo só.
"""

from __future__ import annotations

import functools
import importlib
import inspect
from contextlib import ExitStack
from typing import Any
from unittest.mock import DEFAULT, patch


class patch_all:
    """``patch_all("pkg.a.NOME", "pkg.b.NOME", new=valor)``: o primeiro alvo cria o valor (ou o mock, com
    os mesmos argumentos do ``patch``) e os outros recebem esse mesmo objeto.

    Serve como ``with``, ``start()``/``stop()`` e decorador de função ou de classe. Como decorador, passe
    ``new``: sem ele o mock teria de entrar como argumento do teste."""

    def __init__(self, *targets: str, new: Any = DEFAULT, **kwargs: Any) -> None:
        if not targets:
            raise TypeError("patch_all precisa de pelo menos um alvo")
        self.targets = targets
        self.new = new
        self.kwargs = kwargs
        self._stack: ExitStack | None = None

    def start(self) -> Any:
        stack = ExitStack()
        value = stack.enter_context(patch(self.targets[0], self.new, **self.kwargs))
        for target in self.targets[1:]:
            stack.enter_context(patch(target, value))
        self._stack = stack
        return value

    def stop(self) -> None:
        if self._stack is not None:
            self._stack.close()
            self._stack = None

    def __enter__(self) -> Any:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _copy(self) -> patch_all:
        return patch_all(*self.targets, new=self.new, **self.kwargs)

    def __call__(self, func: Any) -> Any:
        if self.new is DEFAULT:
            raise TypeError("como decorador, patch_all precisa de new=")
        if isinstance(func, type):
            for name in dir(func):
                if name.startswith(patch.TEST_PREFIX) and callable(getattr(func, name)):
                    setattr(func, name, self._copy()(getattr(func, name)))
            return func
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                with self._copy():
                    return await func(*args, **kwargs)

            return async_wrapper

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            with self._copy():
                return func(*args, **kwargs)

        return wrapper


def in_all(modules: tuple[str, ...], name: str, new: Any = DEFAULT, **kwargs: Any) -> patch_all:
    """``patch_all`` em todos os módulos da lista que têm o nome (os que o usam o importam)."""
    targets = [f"{module}.{name}" for module in modules if hasattr(importlib.import_module(module), name)]
    return patch_all(*targets, new=new, **kwargs)


# As partes de cada módulo dividido, a fachada primeiro.
PC_CONTROL = (
    "jarvis.pc.pc_control",
    "jarvis.pc.pc_base",
    "jarvis.pc.windows",
    "jarvis.pc.browser",
    "jarvis.pc.apps",
    "jarvis.pc.tabs",
    "jarvis.pc.screens",
    "jarvis.pc.layouts",
    "jarvis.pc.streaming",
)
COMPUTER_USE = (
    "jarvis.pc.computer_use",
    "jarvis.pc.computer_rules",
    "jarvis.pc.computer_input",
    "jarvis.pc.computer_vision",
    "jarvis.pc.computer_pointer",
)
TOOLS = ("jarvis.tools", "jarvis.tools.common", "jarvis.tools.info", "jarvis.tools.session", "jarvis.tools.mail")
CALENDAR = ("jarvis.alerts.calendar_tools", "jarvis.alerts.calendar_base", "jarvis.alerts.calendar_api")
MEMORY = ("jarvis.memory.memory", "jarvis.memory.memory_store", "jarvis.memory.memory_vectors")
GESTURE_ENGINE = ("jarvis.gestures.gesture_engine", "jarvis.gestures.gesture_poses")
