"""Deterministic system controls (exact volume / mute) without clicking on sliders.

Uses the Windows Core Audio API (IAudioEndpointVolume) through plain ctypes COM, so no
extra dependency is needed. Falls back to the media volume keys if COM is unavailable
(keys move in 2% steps, so the result may differ by 1%).
"""

import ctypes
import logging
import platform
from ctypes import POINTER, byref, c_float, c_int, c_uint, c_void_p
from typing import Optional

logger = logging.getLogger(__name__)

_HRESULT = ctypes.c_long
_CLSCTX_ALL = 23
_E_RENDER = 0
_E_MULTIMEDIA = 1


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def parse(cls, text: str) -> "_GUID":
        h = text.strip("{}").replace("-", "")
        data4 = (ctypes.c_ubyte * 8)(*bytes.fromhex(h[16:]))
        return cls(int(h[0:8], 16), int(h[8:12], 16), int(h[12:16], 16), data4)


_CLSID_MMDeviceEnumerator = _GUID.parse("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_IID_IMMDeviceEnumerator = _GUID.parse("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
_IID_IAudioEndpointVolume = _GUID.parse("{5CDF2C82-841E-4546-9722-0CF74078229A}")


def _vcall(obj: c_void_p, index: int, restype, *signature_and_args):  # type: ignore[no-untyped-def]
    """Call method #index of a COM interface pointer via its vtable."""
    argtypes = signature_and_args[0::2]
    args = signature_and_args[1::2]
    vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    fn = proto(vtbl[index])
    return fn(obj, *args)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"{what} falhou (HRESULT 0x{hr & 0xFFFFFFFF:08X})")


class _EndpointVolume:
    """Context manager that yields the default speaker's IAudioEndpointVolume pointer."""

    def __enter__(self) -> c_void_p:
        try:
            return self._open()
        except BaseException:
            self.__exit__()  # release partial COM refs + CoUninitialize on failure
            raise

    def _open(self) -> c_void_p:
        ole32 = ctypes.windll.ole32
        hr = ole32.CoInitializeEx(None, 0)  # S_OK / S_FALSE / RPC_E_CHANGED_MODE are all fine
        self._uninit = hr in (0, 1)
        self._objs: list[c_void_p] = []
        enum = c_void_p()
        _check(
            ole32.CoCreateInstance(
                byref(_CLSID_MMDeviceEnumerator), None, _CLSCTX_ALL,
                byref(_IID_IMMDeviceEnumerator), byref(enum),
            ),
            "CoCreateInstance(MMDeviceEnumerator)",
        )
        self._objs.append(enum)
        device = c_void_p()
        _check(
            _vcall(enum, 4, _HRESULT, c_int, _E_RENDER, c_int, _E_MULTIMEDIA, POINTER(c_void_p), byref(device)),
            "GetDefaultAudioEndpoint",
        )
        self._objs.append(device)
        volume = c_void_p()
        _check(
            _vcall(
                device, 3, _HRESULT,
                POINTER(_GUID), byref(_IID_IAudioEndpointVolume),
                c_uint, _CLSCTX_ALL,
                c_void_p, None,
                POINTER(c_void_p), byref(volume),
            ),
            "IMMDevice.Activate",
        )
        self._objs.append(volume)
        return volume

    def __exit__(self, *exc: object) -> None:
        for obj in reversed(self._objs):
            if obj:
                _vcall(obj, 2, ctypes.c_ulong)  # Release
        if self._uninit:
            ctypes.windll.ole32.CoUninitialize()


def _require_windows() -> None:
    if platform.system() != "Windows":
        raise OSError("Controle de volume exato disponível apenas no Windows.")


def get_volume() -> int:
    """Return the current master volume (0..100)."""
    _require_windows()
    with _EndpointVolume() as vol:
        level = c_float()
        _check(_vcall(vol, 9, _HRESULT, POINTER(c_float), byref(level)), "GetMasterVolumeLevelScalar")
        return int(round(level.value * 100))


def is_muted() -> bool:
    _require_windows()
    with _EndpointVolume() as vol:
        muted = c_int()
        _check(_vcall(vol, 15, _HRESULT, POINTER(c_int), byref(muted)), "GetMute")
        return bool(muted.value)


def _set_volume_com(percent: int) -> None:
    with _EndpointVolume() as vol:
        _check(
            _vcall(vol, 7, _HRESULT, c_float, c_float(percent / 100.0), c_void_p, None),
            "SetMasterVolumeLevelScalar",
        )
        if percent > 0:
            _check(_vcall(vol, 14, _HRESULT, c_int, 0, c_void_p, None), "SetMute(False)")


def _set_volume_keys(percent: int) -> None:
    import pyautogui

    pyautogui.press("volumedown", presses=50, interval=0.0)
    pyautogui.press("volumeup", presses=round(percent / 2), interval=0.0)


def set_volume(percent: int) -> str:
    """Set the master volume to an exact percentage (0..100) and verify it."""
    target = max(0, min(100, int(round(percent))))
    try:
        _require_windows()
        _set_volume_com(target)
        actual = get_volume()
        return f"Volume ajustado para {actual}%."
    except Exception as exc:
        logger.warning("Core Audio indisponível (%s); usando teclas de volume.", exc)
        _set_volume_keys(target)
        return f"Volume ajustado para ~{target}% (teclas de volume, passos de 2%)."


def change_volume(delta: int) -> str:
    """Raise/lower the volume by `delta` percentage points."""
    try:
        current: Optional[int] = get_volume()
    except Exception:
        current = None
    if current is None:
        import pyautogui

        key = "volumeup" if delta > 0 else "volumedown"
        pyautogui.press(key, presses=max(1, abs(delta) // 2), interval=0.0)
        return f"Volume alterado em ~{delta:+d}% (teclas)."
    return set_volume(current + delta)


def set_mute(muted: bool) -> str:
    try:
        _require_windows()
        with _EndpointVolume() as vol:
            _check(_vcall(vol, 14, _HRESULT, c_int, int(muted), c_void_p, None), "SetMute")
        return "Som mudo." if muted else "Som reativado."
    except Exception:
        import pyautogui

        # The mute key TOGGLES and the current state is unknown: say so honestly.
        pyautogui.press("volumemute")
        return "Tecla de mudo alternada (estado atual não verificável)."
