"""No ``threading.Thread`` subclass of kofin's reuses a name Thread keeps for itself.

``threading.Thread`` keeps its state and helpers on the instance under
underscore names, and calls some of them from ``join()`` and ``is_alive()``:
on Python 3.12 and earlier those call ``self._stop()`` once the thread has
ended, so a subclass that stores a flag as ``_stop`` raises there. The names
below are Thread's from Python 3.11 to 3.14, as well as whatever the running
interpreter's Thread has.
"""

import ast
import threading
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lib"
THREAD_NAMES = {
    "_args",
    "_bootstrap",
    "_bootstrap_inner",
    "_context",
    "_daemonic",
    "_delete",
    "_handle",
    "_ident",
    "_initialized",
    "_invoke_excepthook",
    "_is_stopped",
    "_kwargs",
    "_name",
    "_native_id",
    "_os_thread_handle",
    "_reset_internal_locks",
    "_set_ident",
    "_set_native_id",
    "_set_os_name",
    "_set_tstate_lock",
    "_started",
    "_stderr",
    "_stop",
    "_target",
    "_tstate_lock",
    "_wait_for_tstate_lock",
}
THREAD_NAMES |= {name for name in vars(threading.Thread()) if name.startswith("_")}
THREAD_NAMES |= {
    name
    for name in dir(threading.Thread)
    if name.startswith("_") and not name.startswith("__")
}


def _is_thread(base: ast.expr) -> bool:
    return ast.unparse(base) in {"threading.Thread", "Thread"}


def _clashes(tree: ast.AST):
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef) or not any(map(_is_thread, cls.bases)):
            continue
        for node in ast.walk(cls):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in THREAD_NAMES:
                    yield cls.name, node.name, node.lineno
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                if ast.unparse(node.value) == "self" and node.attr in THREAD_NAMES:
                    yield cls.name, node.attr, node.lineno


def test_no_thread_subclass_reuses_a_name_of_threads():
    offenders = []
    for path in sorted(LIB.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls, name, line in _clashes(tree):
            offenders.append("%s:%d %s.%s" % (path.relative_to(LIB), line, cls, name))
    assert offenders == []


def test_the_guard_sees_a_flag_and_a_method():
    tree = ast.parse(
        "class A(threading.Thread):\n"
        "    def __init__(self):\n"
        "        self._stop = False\n"
        "        self._stopping = False\n"
        "    def _delete(self):\n"
        "        pass\n"
        "class B:\n"
        "    def __init__(self):\n"
        "        self._stop = False\n"
    )
    assert sorted((cls, name) for cls, name, _line in _clashes(tree)) == [
        ("A", "_delete"),
        ("A", "_stop"),
    ]
