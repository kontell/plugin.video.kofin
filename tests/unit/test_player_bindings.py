"""No code calls ``xbmc.Player``'s ``pause()`` or ``stop()``.

Both wait for Kodi's app thread holding Python's GIL, and both can leave
Kodi frozen; ``kodirpc`` pauses, resumes and stops through JSON-RPC, which
releases the GIL for the wait. Any call of ``pause()`` or ``stop()`` on an
object whose source names a player counts.
"""

import ast
from pathlib import Path

LIB = Path(__file__).resolve().parents[2] / "lib"
REFUSED = {"pause", "stop"}


def _player_calls(tree):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in REFUSED
            and "player" in ast.unparse(node.func.value).lower()
        ):
            yield node


def test_no_code_pauses_or_stops_through_the_player_binding():
    offenders = []
    for path in sorted(LIB.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in _player_calls(tree):
            offenders.append(
                "%s:%d %s" % (path.relative_to(LIB), node.lineno, ast.unparse(node))
            )
    assert offenders == []


def test_the_guard_sees_each_spelling():
    tree = ast.parse(
        "self.player.pause()\n"
        "player.stop()\n"
        "xbmc.Player().pause()\n"
        "kodirpc.pause_player()\n"
        "self.thread.stop()\n"
    )
    assert [ast.unparse(node) for node in _player_calls(tree)] == [
        "self.player.pause()",
        "player.stop()",
        "xbmc.Player().pause()",
    ]
