"""
LTE Cell Lock через POST net/lock-freq.

Механизм (cpe-dash, проверен на реальном железе H168-383, WebUI 4.x,
docs/dev/protocol.md §3.4 и §4.2):
  * POST /api/net/lock-freq, lock_mode 2 = блокировка физической соты
    (band + EARFCN + pci); lock_mode 1 = блокировка частоты
    (band + EARFCN); lock_mode 0 = снять блокировку.
  * GET /api/net/lock-freq возвращает 100003 даже с действующей сессией
    (только POST): состояние прочитать нельзя. Оно хранится локально
    (RouterSession.cell_lock_expected) и сверяется с обслуживающей сотой
    из device/signal — как делает cpe-dash (алерт LOCK_DRIFT).
  * Полное снятие блокировки — POST lock-freq с lock_mode 0, затем
    POST net/net-mode со всеми бэндами (AUTO).

ВАЖНО: на Huawei E8372h-153 (2016, WebUI 17.x) этот эндпоинт НЕ
проверен — таблица cpe-dash оставляет cell lock пустым для этой
модели. Поэтому перед любой записью приложение запускает зонд
совместимости (RouterSession.probe_cell_lock_support) и без
положительного вердикта кнопки блокировки недоступны. Ничего не
симулируется: если роутер не поддерживает lock-freq, функция честно
сообщает об этом.

Модуль чистый: работает с данными, запись выполняет core.router.
Никаких «предположенных» payload ни на какие другие эндпоинты.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.errors import error_code
from core.i18n import t
from core.models import Snapshot

LOCK_FREQ_ENDPOINT = 'net/lock-freq'
CELLLOCK_ENDPOINT = 'ntwk/celllock'

LOCK_MODE_UNLOCK = 0
LOCK_MODE_FREQ = 1
LOCK_MODE_CELL = 2

# Диапазоны DL EARFCN по бэндам (3GPP TS 36.101, таблица 5.7.3-1).
DL_EARFCN_RANGES: dict[int, tuple[int, int]] = {
    1: (0, 599), 2: (600, 1199), 3: (1200, 1949), 4: (1950, 2399),
    5: (2400, 2649), 6: (2650, 2749), 7: (2750, 3449), 8: (3450, 3799),
    9: (3800, 4149), 10: (4150, 4749), 11: (4750, 4949), 12: (5010, 5179),
    13: (5180, 5279), 14: (5280, 5379), 17: (5730, 5849), 18: (5850, 5999),
    19: (6000, 6149), 20: (6150, 6449), 21: (6450, 6599), 22: (6600, 7399),
    23: (7500, 7699), 24: (7700, 8039), 25: (8040, 8689), 26: (8690, 9039),
    27: (9040, 9209), 28: (9210, 9659), 29: (9660, 9769), 30: (9770, 9869),
    31: (9870, 9919), 32: (9920, 10359), 33: (36000, 36199),
    34: (36200, 36349), 35: (36350, 36949), 36: (36950, 37549),
    37: (37550, 37749), 38: (37750, 38249), 39: (38250, 38649),
    40: (38650, 39649), 41: (39650, 41589), 42: (41590, 43589),
    43: (43590, 45589), 44: (45590, 46589), 45: (46590, 46789),
    46: (46790, 54539), 47: (54540, 55239), 48: (55240, 56739),
    49: (56740, 57539), 50: (57540, 58039), 51: (58040, 58439),
    52: (58440, 58539), 53: (58540, 58989), 65: (65536, 66435),
    66: (66436, 67335), 67: (67336, 67535), 68: (67536, 67835),
    69: (67836, 68335), 70: (68336, 68535), 71: (68536, 68935),
    72: (68936, 69035), 73: (69036, 69135), 74: (69136, 70335),
    75: (70336, 70545), 76: (70546, 70645), 85: (70646, 70745),
    87: (70746, 70845), 88: (70846, 70945),
}

PCI_MAX_LTE = 503


def band_for_earfcn(earfcn: int) -> int | None:
    """Бэнд по DL EARFCN (диапазоны не пересекаются)."""
    for band, (low, high) in DL_EARFCN_RANGES.items():
        if low <= earfcn <= high:
            return band
    return None


def earfcn_in_band(band: int, earfcn: int) -> bool:
    """EARFCN внутри DL-диапазона бэнда."""
    span = DL_EARFCN_RANGES.get(band)
    return span is not None and span[0] <= earfcn <= span[1]


@dataclass(frozen=True, slots=True)
class CellLockSettings:
    """Физическая сота LTE: бэнд + DL EARFCN + PCI."""
    band: int
    earfcn: int
    pci: int

    @classmethod
    def from_snapshot(cls, snap: Snapshot | None) -> CellLockSettings | None:
        """Обслуживающая сота из снимка; None — данных не хватает."""
        if (snap is None or not snap.bands or snap.earfcn is None
                or snap.pci is None):
            return None
        return cls(snap.bands[0], snap.earfcn, snap.pci)

    def validate(self, supported_bands: Any = ()) -> None:
        """Проверяет значения до записи. Ошибка — ValueError."""
        if not 1 <= self.band <= 88:
            raise ValueError(t("Бэнд вне диапазона 1–88."))
        supported = [int(b) for b in supported_bands]
        if supported and self.band not in supported:
            raise ValueError(t("Бэнд не поддерживается модемом."))
        if not earfcn_in_band(self.band, self.earfcn):
            raise ValueError(t("EARFCN вне диапазона бэнда."))
        if not 0 <= self.pci <= PCI_MAX_LTE:
            raise ValueError(t("PCI вне диапазона 0–503."))

    def label(self) -> str:
        return f"B{self.band} · EARFCN {self.earfcn} · PCI {self.pci}"


def build_lock_freq_payload(settings: CellLockSettings | None, *,
                           lock_mode: int) -> dict[str, Any]:
    """Dict для post_set('net/lock-freq', ...) — точный формат cpe-dash §4.2.

    lock_mode 2 — блокировка соты (нужны settings); 1 — блокировка
    частоты (settings без PCI); 0 — снятие блокировки (settings не нужны,
    freq_infos и all_bands пустые, как в buildUnlockAllLocksXml).
    """
    if lock_mode == LOCK_MODE_UNLOCK:
        return {'lte_info': {'lock_mode': '0', 'freq_infos': '',
                             'all_bands': ''}}
    if settings is None:
        raise ValueError(t("Для блокировки нужна сота."))
    freq_info: dict[str, Any] = {'band': str(settings.band),
                                 'freq': str(settings.earfcn)}
    if lock_mode == LOCK_MODE_CELL:
        freq_info['pci'] = str(settings.pci)
    elif lock_mode != LOCK_MODE_FREQ:
        raise ValueError(t("Неизвестный lock_mode."))
    return {'lte_info': {'lock_mode': str(lock_mode),
                         'freq_infos': {'freq_info': freq_info},
                         'all_bands': '4'}}


@dataclass(frozen=True, slots=True)
class CellLockPlan:
    """Что именно будет записано в net/lock-freq."""
    settings: CellLockSettings | None
    lock_mode: int
    expected: CellLockSettings | None = field(default=None, compare=False,
                                              repr=False)


# ---- зонд совместимости ----

# Вердикты зонда: 'supported' — GET lock-freq вернул состояние;
# 'post_only' — GET вернул 100003 при живой сессии (как на H168-383);
# 'unsupported' — 100002 или редирект на главную; 'unknown' — зонд не
# дал ответа (нет сырого GET, ошибка сети, сессия истекла).
PROBE_VERDICTS = ('supported', 'post_only', 'unsupported', 'unknown')


@dataclass(frozen=True, slots=True)
class CellLockProbeResult:
    """Результат зонда совместимости (только чтение)."""
    verdict: str
    lock_freq_raw: dict[str, Any] | None = None
    celllock_raw: dict[str, Any] | None = None
    error: str | None = None

    @property
    def compatible(self) -> bool:
        """Можно ли пробовать запись в net/lock-freq."""
        return self.verdict in ('supported', 'post_only')

    def to_dict(self) -> dict[str, Any]:
        return {'verdict': self.verdict,
                'lock_freq': self.lock_freq_raw,
                'celllock': self.celllock_raw,
                'error': self.error}


def classify_probe(lock_freq: dict[str, Any] | BaseException | None,
                   celllock: dict[str, Any] | BaseException | None,
                   *, session_alive: bool) -> CellLockProbeResult:
    """Вердикт по двум GET. 100003 — это НЕ «не поддерживается».

    GET lock-freq при живой сессии возвращает 100003 и на моделях,
    где эндпоинт есть (H168-383): это 'post_only'. Если сессия при
    этом мертва, отличить нельзя — вердикт 'unknown'.
    """
    if isinstance(lock_freq, dict):
        return CellLockProbeResult('supported', lock_freq,
                                   celllock if isinstance(celllock, dict)
                                   else None)
    code = error_code(lock_freq) if isinstance(lock_freq, BaseException) else None
    if code == 100003:
        if session_alive:
            return CellLockProbeResult(
                'post_only', None,
                celllock if isinstance(celllock, dict) else None)
        return CellLockProbeResult('unknown', None, None,
                                   t("Сессия истекла — войдите заново и "
                                     "повторите проверку."))
    if code == 100002:
        return CellLockProbeResult('unsupported', None,
                                   celllock if isinstance(celllock, dict)
                                   else None)
    if lock_freq is None:
        return CellLockProbeResult('unknown', None, None,
                                   t("Зонд не выполнен."))
    message = str(lock_freq) if isinstance(lock_freq, BaseException) else ""
    return CellLockProbeResult('unknown', None, None,
                               message[:200] if message else None)


# ---- проверка удержания блокировки по сигналу ----

def matches_snapshot(settings: CellLockSettings, snap: Snapshot | None) -> bool:
    """Обслуживающая сота — та, что заблокирована."""
    if snap is None or not snap.registered:
        return False
    return (bool(snap.bands) and snap.bands[0] == settings.band
            and snap.earfcn == settings.earfcn
            and snap.pci == settings.pci)


@dataclass
class CellLockTracker:
    """Сверяет ожидаемую соту с device/signal тик за тиком.

    Возвращает событие один раз: 'confirmed' — сота держится
    confirm_ticks опросов подряд; 'drift' — после подтверждения модем
    ушёл на другую соту (LOCK_DRIFT); 'wan_lost' — нет регистрации
    wan_lost_seconds подряд (связь пропала — повод снять блокировку).
    """
    settings: CellLockSettings
    confirm_ticks: int = 3
    wan_lost_seconds: float = 180.0
    _consecutive: int = field(default=0, init=False, repr=False)
    _confirmed: bool = field(default=False, init=False, repr=False)
    _drift_reported: bool = field(default=False, init=False, repr=False)
    _wan_lost_reported: bool = field(default=False, init=False, repr=False)
    _unregistered_since: float | None = field(default=None, init=False,
                                               repr=False)

    @property
    def confirmed(self) -> bool:
        return self._confirmed

    def observe(self, snap: Snapshot | None, now: float) -> str | None:
        if snap is None:
            return None
        if not snap.registered:
            if self._unregistered_since is None:
                self._unregistered_since = now
            elif (not self._wan_lost_reported
                    and now - self._unregistered_since >= self.wan_lost_seconds):
                self._wan_lost_reported = True
                return 'wan_lost'
            return None
        self._unregistered_since = None
        if matches_snapshot(self.settings, snap):
            self._consecutive += 1
            self._drift_reported = False
            if not self._confirmed and self._consecutive >= self.confirm_ticks:
                self._confirmed = True
                return 'confirmed'
            return None
        self._consecutive = 0
        if self._confirmed and not self._drift_reported:
            self._drift_reported = True
            return 'drift'
        return None
