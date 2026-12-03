"""The only door to a synthetic tap.

`InputDevice` is deliberately one method wide: a controller decides where and
why, and a device turns that decision into ``adb shell input tap <x> <y>``.
Tests inject a recording fake, so no test spawns adb (docs/03-conventions.md).
"""

from __future__ import annotations

import subprocess
from typing import Protocol

from aliexpress_coins.control.errors import InputError
from aliexpress_coins.transport import AdbResult, AdbRunner, SubprocessAdbRunner

__all__ = [
    'AdbInputDevice',
    'DragDevice',
    'InputDevice',
    'InputResult',
    'InputRunner',
    'KeyDevice',
    'SubprocessInputRunner',
    'SwipeDevice',
    'TextDevice',
]

InputResult = AdbResult
"""An input invocation's raw bytes and exit status (the shared transport type)."""

InputRunner = AdbRunner
"""The shared adb transport seam; alias kept for the input-device vocabulary."""

SubprocessInputRunner = SubprocessAdbRunner
"""The real transport; alias kept for the input-device vocabulary."""

_PREVIEW_BYTES = 200


class InputDevice(Protocol):
    """One method that synthesises a tap at a screen pixel."""

    def tap(self, x: int, y: int) -> None:
        """Tap the screen at ``(x, y)``."""
        ...


class KeyDevice(Protocol):
    """An input device that can press a named Android key.

    Kept separate from :class:`InputDevice` so a tap-only fake stays a valid
    device. The controller checks for this capability only on the paths that
    need a key (the surprise-item detail page's BACK, for example), and raises
    a clear input error rather than silently doing nothing.
    """

    def keyevent(self, key: str) -> None:
        """Press ``key`` (a ``KEYCODE_*`` name)."""
        ...


class SwipeDevice(Protocol):
    """An input device that can drag between two screen points."""

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        """Swipe from ``(x1, y1)`` to ``(x2, y2)`` over ``duration_ms``."""
        ...


class DragDevice(Protocol):
    """An input device that can pick up a launcher item and drop it elsewhere.

    A launcher widget is removed by a long-press drag to the launcher's own
    ``Remove`` target. ``input swipe`` moves immediately and scrolls a list;
    ``input draganddrop`` holds first, which is what the launcher's long-press
    recogniser needs (#204).
    """

    def draganddrop(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        """Drag from ``(x1, y1)`` to ``(x2, y2)`` over ``duration_ms``."""
        ...


class TextDevice(Protocol):
    """An input device that can type into the focused field."""

    def text(self, value: str) -> None:
        """Type ``value`` as text, not as key presses."""
        ...


def _encoded_text(value: str) -> str:
    """Encode spaces the way ``adb shell input text`` expects them."""
    return value.replace(' ', '%s')


def _preview(data: bytes) -> str:
    if len(data) <= _PREVIEW_BYTES:
        return repr(data)
    return f'{data[:_PREVIEW_BYTES]!r}... ({len(data)} bytes)'


class AdbInputDevice:
    """Synthesise taps on one configured adb serial."""

    def __init__(
        self,
        serial: str,
        *,
        runner: InputRunner | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not serial.strip():
            raise ValueError('an adb serial is required')
        if timeout <= 0:
            raise ValueError('the adb timeout must be positive')
        self._serial = serial
        self._runner = runner if runner is not None else SubprocessInputRunner()
        self._timeout = timeout

    def tap(self, x: int, y: int) -> None:
        """Run ``adb -s <serial> shell input tap <x> <y>``."""
        self._run_input('tap', str(x), str(y))

    def keyevent(self, key: str) -> None:
        """Run ``adb -s <serial> shell input keyevent <KEYCODE_* >``."""
        if not key.strip():
            raise ValueError('a key name is required')
        self._run_input('keyevent', key)

    def text(self, value: str) -> None:
        """Run ``adb -s <serial> shell input text <encoded>``."""
        typed = value.strip()
        if not typed:
            raise ValueError('text to type is required')
        if '\n' in typed or '\r' in typed:
            raise ValueError('typed text must not contain a line break')
        self._run_input('text', _encoded_text(typed))

    def swipe(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        """Run ``adb -s <serial> shell input swipe <x1> <y1> <x2> <y2> <ms>``."""
        if duration_ms <= 0:
            raise ValueError(f'the swipe duration must be positive, got {duration_ms!r}')
        self._run_input('swipe', str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def draganddrop(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        """Run ``adb -s <serial> shell input draganddrop <x1> <y1> <x2> <y2> <ms>``.

        Unlike ``swipe`` this command holds the pointer down before moving it,
        so the launcher can start a long-press drag. It is the measured way to
        remove the 2x2 coins widget without root (#204).
        """
        if duration_ms <= 0:
            raise ValueError(f'the drag duration must be positive, got {duration_ms!r}')
        self._run_input('draganddrop', str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def _run_input(self, *command: str) -> None:
        args = ('adb', '-s', self._serial, 'shell', 'input', *command)
        try:
            result = self._runner(args, self._timeout)
        except subprocess.TimeoutExpired as exc:
            raise InputError(f'adb input timed out after {self._timeout:g}s: {" ".join(args)}') from exc
        except OSError as exc:
            raise InputError(f'could not run adb input: {exc}') from exc

        if result.returncode != 0:
            raise InputError(
                f'adb input {command[0]} exited {result.returncode}: '
                f'{_preview(result.stdout)} {_preview(result.stderr)}',
            )
