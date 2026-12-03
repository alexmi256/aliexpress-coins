"""The synthesised widget visit is fired once and recorded (issue #205)."""

from __future__ import annotations

import pytest

from aliexpress_coins.runner.device import (
    ADC_ACTIVITY,
    WIDGET_LANDING_SECONDS,
    AdbDevice,
)
from aliexpress_coins.runner.errors import DeviceError
from aliexpress_coins.tasks.surface import WIDGET_LAUNCH_DEEP_LINK, widget_launch_deep_link
from tests.support.adb import ScriptedAdbRunner, fail, ok

_FOCUS = f'mCurrentFocus=Window{{abc u0 {ADC_ACTIVITY}}}'
_LAUNCHER_FOCUS = 'mCurrentFocus=Window{abc u0 com.android.launcher3/com.android.launcher3.Launcher}'


def test_the_widget_link_keeps_every_captured_parameter_and_uses_a_fresh_tid() -> None:
    fixed = '11111111-1111-4111-8111-111111111111'

    uri, used = widget_launch_deep_link(fixed)

    assert used == fixed
    assert uri == WIDGET_LAUNCH_DEEP_LINK.format(launch_tid=fixed)
    for fragment in (
        'aliexpress://goto?url=https%3A%2F%2Fm.aliexpress.com%2Fp%2Fcoin-index%2Findex.html',
        '%3F_immersiveMode%3Dtrue',
        '%26adc_manifest%3Dcoinindex',
        '%26disableNav%3Dtrue',
        '%26from%3Dwidget',
        '%26aewidget_status%3DsignedAndHasWaitReceiveCoins',
        '%26bizId%3Dcoins',
        '%26widgetId%3Dwidget_coin_2x2_normal',
        '%26user_growth_scene%3Dwidget',
        '%26aewidget_biz_version%3D1',
        '%26aewidget_widgetId%3Dwidget_coin_2x2_normal',
        '%26aewidget_bizId%3Dcoins',
        '%26aewidget_login%3Dtrue',
        '%26aewidget_deviceLevel%3D1',
        '%26wh_ttid%3Dadc',
    ):
        assert fragment in uri

    first_uri, first_tid = widget_launch_deep_link()
    second_uri, second_tid = widget_launch_deep_link()

    assert first_tid != second_tid
    assert first_uri != second_uri
    assert first_tid in first_uri
    assert second_tid in second_uri


def test_firing_the_widget_link_records_the_uri_and_adc_activity() -> None:
    runner = ScriptedAdbRunner(ok('Starting: Intent'), ok(_FOCUS))
    sleeps: list[float] = []
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=sleeps.append)

    result = device.fire_widget_link()

    assert result.landed is True
    assert result.activity == ADC_ACTIVITY
    assert result.launch_tid in result.uri
    assert result.uri == runner.calls[0][9]
    assert runner.calls[0][:9] == (
        'adb',
        '-s',
        'usb-serial',
        'shell',
        'am',
        'start',
        '-a',
        'android.intent.action.VIEW',
        '-d',
    )
    assert runner.calls[1] == ('adb', '-s', 'usb-serial', 'shell', 'dumpsys', 'window', 'windows')
    assert sleeps == [WIDGET_LANDING_SECONDS]
    assert result.as_dict()['fired'] is True


def test_a_widget_link_that_lands_elsewhere_is_reported_not_raised() -> None:
    runner = ScriptedAdbRunner(ok('Starting: Intent'), ok(_LAUNCHER_FOCUS))
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    result = device.fire_widget_link()

    assert result.landed is False
    assert result.activity == 'com.android.launcher3/com.android.launcher3.Launcher'
    assert 'not AdcActivity' in result.detail


def test_an_unreadable_widget_landing_is_reported_not_raised() -> None:
    runner = ScriptedAdbRunner(
        ok('Starting: Intent'),
        ok('no focus fields here'),
        ok('still no focus fields here'),
    )
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    result = device.fire_widget_link()

    assert result.landed is False
    assert result.activity is None
    assert 'could not be read' in result.detail
    assert runner.calls[-1] == ('adb', '-s', 'usb-serial', 'shell', 'dumpsys', 'window')


def test_the_focused_activity_falls_back_to_the_full_window_dump() -> None:
    runner = ScriptedAdbRunner(
        ok('Starting: Intent'),
        ok('WINDOW MANAGER WINDOWS (dumpsys window windows)\n  no focus summary here'),
        ok(f'WINDOW MANAGER (dumpsys window)\n  {_FOCUS}'),
    )
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    result = device.fire_widget_link()

    assert result.landed is True
    assert result.activity == ADC_ACTIVITY
    assert runner.calls[-1] == ('adb', '-s', 'usb-serial', 'shell', 'dumpsys', 'window')


def test_a_widget_link_that_fails_to_start_is_a_device_error() -> None:
    runner = ScriptedAdbRunner(ok('Error: Activity not started, unable to resolve Intent'))
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    with pytest.raises(DeviceError, match='did not start'):
        device.fire_widget_link()

    assert len(runner.calls) == 1


def test_a_failed_window_read_after_the_widget_link_is_a_device_error() -> None:
    runner = ScriptedAdbRunner(ok('Starting: Intent'), fail('dumpsys failed'))
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    with pytest.raises(DeviceError, match='dumpsys window windows'):
        device.fire_widget_link()


def test_a_failed_full_window_fallback_is_a_device_error() -> None:
    runner = ScriptedAdbRunner(ok('Starting: Intent'), ok('no focus'), fail('dumpsys failed'))
    device = AdbDevice('usb-serial', runner=runner, app_settle_seconds=0, settle=lambda _seconds: None)

    with pytest.raises(DeviceError, match='dumpsys window exited'):
        device.fire_widget_link()
