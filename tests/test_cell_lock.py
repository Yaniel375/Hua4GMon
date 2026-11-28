"""LTE Cell Lock: чистая логика, зонд и запись на поддельном роутере."""
import pytest

pytest.importorskip("huawei_lte_api")

import core
from core.cell_lock import (
    CellLockProbeResult,
    CellLockSettings,
    CellLockTracker,
    band_for_earfcn,
    build_lock_freq_payload,
    classify_probe,
    earfcn_in_band,
    matches_snapshot,
)
from core.demo import DemoApiError
from tests.fake_huawei import PASSWORD, FakeRouter


def _snap(**overrides):
    raw = {
        'rsrp': '-88dBm', 'rsrq': '-9.0dB', 'rssi': '-61dBm', 'sinr': '14dB',
        'pci': '287', 'cell_id': str(180123 * 256 + 12),
        'earfcn': 'DL:1300 UL:19300', 'band': '3',
        'ConnectionStatus': '901',
    }
    raw.update(overrides)
    return core.build_snapshot(raw, [1, 3, 7, 20])


# ---- EARFCN (TS 36.101) ----

def test_band_for_earfcn():
    assert band_for_earfcn(300) == 1
    assert band_for_earfcn(1199) == 2
    assert band_for_earfcn(1200) == 3
    assert band_for_earfcn(1300) == 3
    assert band_for_earfcn(3000) == 7
    assert band_for_earfcn(6300) == 20
    assert band_for_earfcn(9500) == 28
    assert band_for_earfcn(38000) == 38
    assert band_for_earfcn(99999) is None


def test_earfcn_in_band():
    assert earfcn_in_band(3, 1200) and earfcn_in_band(3, 1949)
    assert not earfcn_in_band(3, 1950)
    assert not earfcn_in_band(99, 1300)


# ---- валидация ----

def test_settings_validate_ok():
    CellLockSettings(3, 1300, 287).validate([1, 3, 7, 20])


def test_settings_validate_rejects():
    with pytest.raises(ValueError):
        CellLockSettings(3, 1300, 504).validate()
    with pytest.raises(ValueError):
        CellLockSettings(3, 3000, 287).validate()
    with pytest.raises(ValueError):
        CellLockSettings(8, 3600, 287).validate([1, 3, 7, 20])
    with pytest.raises(ValueError):
        CellLockSettings(99, 1300, 287).validate()


def test_settings_from_snapshot():
    snap = _snap()
    assert snap.registered
    settings = CellLockSettings.from_snapshot(snap)
    assert settings == CellLockSettings(3, 1300, 287)
    assert settings.label() == "B3 · EARFCN 1300 · PCI 287"
    assert CellLockSettings.from_snapshot(None) is None
    assert CellLockSettings.from_snapshot(_snap(pci=None)) is None


# ---- payload (cpe-dash §4.2) ----

def test_build_lock_freq_payload_cell():
    payload = build_lock_freq_payload(CellLockSettings(3, 1850, 211),
                                     lock_mode=2)
    assert payload == {
        'lte_info': {
            'lock_mode': '2',
            'freq_infos': {'freq_info': {'band': '3', 'freq': '1850',
                                         'pci': '211'}},
            'all_bands': '4'}}


def test_build_lock_freq_payload_freq_and_unlock():
    payload = build_lock_freq_payload(CellLockSettings(3, 1850, 211),
                                     lock_mode=1)
    assert payload['lte_info']['freq_infos'] == {
        'freq_info': {'band': '3', 'freq': '1850'}}
    assert build_lock_freq_payload(None, lock_mode=0) == {
        'lte_info': {'lock_mode': '0', 'freq_infos': '', 'all_bands': ''}}
    with pytest.raises(ValueError):
        build_lock_freq_payload(None, lock_mode=2)
    with pytest.raises(ValueError):
        build_lock_freq_payload(CellLockSettings(3, 1300, 1), lock_mode=9)


# ---- зонд ----

def test_classify_probe():
    assert classify_probe({'lock': 'state'}, None,
                          session_alive=True).verdict == 'supported'
    assert classify_probe({'lock': 'state'}, None,
                          session_alive=True).compatible
    assert classify_probe(DemoApiError('x', 100003), None,
                          session_alive=True).verdict == 'post_only'
    assert classify_probe(DemoApiError('x', 100003), None,
                          session_alive=False).verdict == 'unknown'
    assert classify_probe(DemoApiError('x', 100002), None,
                          session_alive=True).verdict == 'unsupported'
    assert not classify_probe(DemoApiError('x', 100002), None,
                              session_alive=True).compatible
    assert classify_probe(None, None, session_alive=True).verdict == 'unknown'
    assert classify_probe(DemoApiError('boom', 0), None,
                          session_alive=True).verdict == 'unknown'
    assert isinstance(CellLockProbeResult('supported').to_dict(), dict)


# ---- трекер удержания ----

def test_tracker_confirms_after_ticks():
    tracker = CellLockTracker(CellLockSettings(3, 1300, 287), confirm_ticks=3)
    snap = _snap()
    assert tracker.observe(snap, 0.0) is None
    assert tracker.observe(snap, 1.0) is None
    assert tracker.observe(snap, 2.0) == 'confirmed'
    assert tracker.confirmed
    assert tracker.observe(snap, 3.0) is None


def test_tracker_drift_after_confirmed():
    tracker = CellLockTracker(CellLockSettings(3, 1300, 287), confirm_ticks=1)
    assert tracker.observe(_snap(), 0.0) == 'confirmed'
    assert tracker.observe(_snap(pci='112', earfcn='DL:6300 UL:24300',
                                 band='20'), 1.0) == 'drift'
    assert tracker.observe(_snap(pci='112', earfcn='DL:6300 UL:24300',
                                 band='20'), 2.0) is None


def test_tracker_wan_lost():
    tracker = CellLockTracker(CellLockSettings(3, 1300, 287),
                              wan_lost_seconds=180.0)
    tracker.observe(_snap(), 0.0)
    off = _snap(ServiceStatus='0', ConnectionStatus='902')
    assert not off.registered
    assert tracker.observe(off, 10.0) is None
    assert tracker.observe(off, 189.0) is None
    assert tracker.observe(off, 190.0) == 'wan_lost'
    assert tracker.observe(off, 200.0) is None


def test_matches_snapshot():
    settings = CellLockSettings(3, 1300, 287)
    assert matches_snapshot(settings, _snap())
    assert not matches_snapshot(settings, _snap(pci='112'))
    assert not matches_snapshot(settings, _snap(ServiceStatus='0'))


# ---- интеграция с поддельным роутером (настоящая huawei-lte-api) ----

@pytest.fixture
def router():
    with FakeRouter() as fr:
        yield fr


@pytest.fixture
def session(router):
    s = core.RouterSession(router.address, PASSWORD, timeout=3)
    s.open()
    yield s
    s.close()


def test_probe_post_only_on_supported_firmware(router, session):
    result = session.probe_cell_lock_support()
    assert result.verdict == 'post_only'
    assert result.compatible
    assert '/api/net/lock-freq' in router.state.gets


def test_probe_unsupported_firmware(router, session):
    router.state.lock_freq_supported = False
    result = session.probe_cell_lock_support()
    assert result.verdict == 'unsupported'
    assert not result.compatible


def test_apply_and_unlock_cell_lock(router, session):
    plan = session.plan_cell_lock(CellLockSettings(3, 1300, 287))
    assert session.apply_cell_lock(plan) is True
    assert session.cell_lock_expected == CellLockSettings(3, 1300, 287)
    assert router.state.lock_freq_payload == {
        'lte_info': {
            'lock_mode': '2',
            'freq_infos': {'freq_info': {'band': '3', 'freq': '1300',
                                         'pci': '287'}},
            'all_bands': '4'}}
    assert session.unlock_cell() is True
    assert session.cell_lock_expected is None
    # Элементы <freq_infos></freq_infos> и <all_bands></all_bands> при
    # обратном разборе XML дают None — таков формат разблокировки §4.2.
    assert router.state.lock_freq_payload == {
        'lte_info': {'lock_mode': '0', 'freq_infos': None, 'all_bands': None}}


def test_apply_cell_lock_rejected_without_support(router, session):
    router.state.lock_freq_supported = False
    with pytest.raises(Exception) as excinfo:
        session.apply_cell_lock(
            session.plan_cell_lock(CellLockSettings(3, 1300, 287)))
    assert getattr(excinfo.value, 'code', None) == 100002


def test_plan_cell_lock_validates_band(router, session):
    with pytest.raises(ValueError):
        session.plan_cell_lock(CellLockSettings(8, 3600, 287))


def test_probe_in_diagnostics(router, session):
    session.probe_cell_lock_support()
    dumps, _errors = session.collect_diagnostics()
    assert dumps['cell_lock_probe']['verdict'] == 'post_only'
