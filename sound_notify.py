"""Sound completion notifications requested through Project Files MCP."""

from __future__ import annotations

import io
import math
import os
import struct
import threading
from typing import Any, Callable
import wave

try:
    import winsound as _winsound
except ImportError:
    _winsound = None


VALID_SOUNDS = ("chime", "bell", "system")
VALID_KINDS = ("ok", "error", "warn")
DEFAULT_SOUND_STYLE = "chime"

_SAMPLE_RATE = 22_050
_WAV_CACHE: dict[tuple[str, str], bytes] = {}
_WAV_LOCK = threading.Lock()
_PLAY_LOCK = threading.Lock()


def normalize_sound_style(style: Any) -> str:
    cleaned = str(style or "").strip().casefold()
    return cleaned if cleaned in VALID_SOUNDS else DEFAULT_SOUND_STYLE


def normalize_kind(kind: Any) -> str:
    cleaned = str(kind or "").strip().casefold()
    if cleaned in ("err", "fail", "failed", "error"):
        return "error"
    if cleaned in ("warn", "warning"):
        return "warn"
    return "ok"


def _synth_notes(notes: tuple[tuple[float, float, float, float], ...], *, volume: float = 0.28) -> bytes:
    """Synthesize smooth PCM 16-bit mono WAV bytes from (start_s, dur_s, freq_hz, harmonic_mix) notes."""
    total_s = max((start + dur for start, dur, _, _ in notes), default=0.25) + 0.03
    total_samples = max(1, int(total_s * _SAMPLE_RATE))
    buf = [0.0] * total_samples
    attack_s = 0.008

    for start_s, dur_s, freq_hz, harmonic in notes:
        i0 = max(0, int(start_s * _SAMPLE_RATE))
        count = max(1, int(dur_s * _SAMPLE_RATE))
        i1 = min(total_samples, i0 + count)
        n = max(1, i1 - i0)
        attack_n = max(1, int(attack_s * _SAMPLE_RATE))
        two_pi_f = 2.0 * math.pi * freq_hz / _SAMPLE_RATE
        for idx in range(n):
            t_rel = idx / n
            env = math.exp(-4.6 * t_rel)
            if idx < attack_n:
                env *= idx / attack_n
            if idx > n - attack_n:
                env *= max(0.0, (n - idx) / attack_n)
            sample = math.sin(two_pi_f * idx)
            if harmonic > 0.0:
                sample = (1.0 - harmonic) * sample + harmonic * math.sin(2.0 * two_pi_f * idx)
            buf[i0 + idx] += sample * env * volume

    pcm = bytearray()
    for val in buf:
        clamped = max(-0.98, min(0.98, val))
        pcm.extend(struct.pack("<h", int(clamped * 32767)))

    out = io.BytesIO()
    with wave.open(out, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(_SAMPLE_RATE)
        wav_file.writeframes(bytes(pcm))
    return out.getvalue()


def build_wav_bytes(kind: str = "ok", style: str = DEFAULT_SOUND_STYLE) -> bytes:
    norm_kind = normalize_kind(kind)
    norm_style = normalize_sound_style(style)
    key = (norm_style, norm_kind)
    with _WAV_LOCK:
        cached = _WAV_CACHE.get(key)
        if cached is not None:
            return cached
        if norm_style == "bell":
            if norm_kind == "ok":
                data = _synth_notes(((0.0, 0.44, 1046.50, 0.22),), volume=0.24)
            else:
                data = _synth_notes(((0.0, 0.16, 440.0, 0.14), (0.18, 0.22, 415.30, 0.14)), volume=0.25)
        else:
            # Default warm two-note chime
            if norm_kind == "ok":
                data = _synth_notes(((0.0, 0.18, 587.33, 0.16), (0.13, 0.30, 880.00, 0.18)), volume=0.26)
            elif norm_kind == "warn":
                data = _synth_notes(((0.0, 0.18, 523.25, 0.16), (0.15, 0.24, 523.25, 0.14)), volume=0.25)
            else:
                data = _synth_notes(((0.0, 0.18, 523.25, 0.16), (0.14, 0.28, 392.00, 0.14)), volume=0.26)
        _WAV_CACHE[key] = data
        return data


def _play_blocking(kind: str, style: str) -> bool:
    if os.name != "nt" or _winsound is None:
        return False
    norm_kind = normalize_kind(kind)
    norm_style = normalize_sound_style(style)
    with _PLAY_LOCK:
        try:
            if norm_style == "system":
                flag = _winsound.MB_ICONASTERISK if norm_kind == "ok" else _winsound.MB_ICONEXCLAMATION
                _winsound.MessageBeep(flag)
                return True
            wav_bytes = build_wav_bytes(norm_kind, norm_style)
            _winsound.PlaySound(wav_bytes, _winsound.SND_MEMORY)
            return True
        except RuntimeError:
            return False


def play_sound(kind: str = "ok", style: str = DEFAULT_SOUND_STYLE, *, async_play: bool = True) -> bool:
    """Play a completion sound notification on Windows (no-op on non-Windows)."""
    if os.name != "nt" or _winsound is None:
        return False
    norm_kind = normalize_kind(kind)
    norm_style = normalize_sound_style(style)
    if not async_play:
        return _play_blocking(norm_kind, norm_style)
    thread = threading.Thread(
        target=_play_blocking,
        args=(norm_kind, norm_style),
        name="mcp-sound-notify",
        daemon=True,
    )
    thread.start()
    return True


class CompletionNotifier:
    """Play a completion sound when an MCP client reports the outcome."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        style: str = DEFAULT_SOUND_STYLE,
        play_fn: Callable[[str, str], Any] | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.style = normalize_sound_style(style)
        self._play_fn = play_fn

    def _dispatch_play(self, kind: str) -> bool:
        if not self.enabled:
            return False
        if self._play_fn is not None:
            self._play_fn(kind, self.style)
            return True
        return play_sound(kind, self.style, async_play=True)

    def notify_now(self, kind: str = "ok", message: str = "") -> dict[str, Any]:
        norm_kind = normalize_kind(kind)
        clean_msg = str(message or "").strip()[:200]
        played = self._dispatch_play(norm_kind)
        out: dict[str, Any] = {
            "notified": bool(played),
            "enabled": self.enabled,
            "kind": norm_kind,
            "style": self.style,
        }
        if clean_msg:
            out["message"] = clean_msg
        return out
