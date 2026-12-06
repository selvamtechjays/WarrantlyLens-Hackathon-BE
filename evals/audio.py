"""Audio for voice evals: speech sources, workshop noise, SNR mixing.

Speech source per utterance, in priority order:
  1. Real recording:  evals/audio/recorded/<case_id>/turn<N>.wav  (or confirm.wav, fallback.wav)
  2. Gemini TTS (cached in evals/audio/cache/) - a multilingual synthetic voice

Noise source per profile:
  1. Real workshop recordings: evals/audio/noise/<profile>*.wav  (record a real bay: air tools, compressor, engines)
  2. Synthetic approximation generated here (compressor, impact_wrench, engine_idle, workshop_mix)

Synthetic speech + synthetic noise is a proxy. For the noise-resilience claim, record real garage audio
into evals/audio/noise/ (and ideally real mechanics into evals/audio/recorded/) and rerun.
"""

from __future__ import annotations

import hashlib
import wave
from pathlib import Path

import numpy as np

from app.core.config import make_genai_client

AUDIO_DIR = Path(__file__).parent / "audio"
CACHE_DIR = AUDIO_DIR / "cache"
NOISE_DIR = AUDIO_DIR / "noise"
RECORDED_DIR = AUDIO_DIR / "recorded"

LIVE_INPUT_RATE = 16000
TTS_TIMEOUT_S = 45
TTS_RATE = 24000
SYNTHETIC_PROFILES = ("compressor", "impact_wrench", "engine_idle", "workshop_mix")

# Mechanic -> TTS voice (prebuilt Gemini voices).
VOICES = {"M-101": "Puck", "M-102": "Charon", "M-103": "Kore"}


# --------------------------------------------------------------------------- wav io / dsp


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        raise ValueError(f"{path}: only 16-bit PCM WAV is supported")
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    return data, sr


def write_wav(path: Path, data: np.ndarray, sr: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(data, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def resample(data: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst:
        return data
    if dst < src:  # windowed-sinc low-pass before decimation to avoid aliasing
        cutoff = 0.45 * dst / src
        taps = np.arange(-64, 65)
        kernel = np.sinc(2 * cutoff * taps) * np.hamming(len(taps))
        kernel /= kernel.sum()
        data = np.convolve(data, kernel, mode="same")
    duration = len(data) / src
    t_dst = np.arange(int(duration * dst)) / dst
    return np.interp(t_dst, np.arange(len(data)) / src, data).astype(np.float32)


def to_pcm16_bytes(data: np.ndarray) -> bytes:
    return (np.clip(data, -1, 1) * 32767).astype(np.int16).tobytes()


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x)) + 1e-12))


def active_rms(speech: np.ndarray, sr: int, frame_ms: int = 30) -> float:
    """RMS over voiced frames only, so leading/trailing silence doesn't distort the SNR."""
    n = max(1, int(sr * frame_ms / 1000))
    frames = [speech[i : i + n] for i in range(0, len(speech) - n + 1, n)]
    if not frames:
        return rms(speech)
    energies = np.array([rms(f) for f in frames])
    voiced = energies[energies > 0.1 * energies.max()]
    return float(np.sqrt(np.mean(np.square(voiced)))) if len(voiced) else rms(speech)


# --------------------------------------------------------------------------- noise


def _pink(n: int, rng: np.random.Generator) -> np.ndarray:
    white = rng.standard_normal(n)
    spectrum = np.fft.rfft(white)
    freqs = np.arange(len(spectrum))
    spectrum[1:] /= np.sqrt(freqs[1:])
    pink = np.fft.irfft(spectrum, n)
    return pink / (np.abs(pink).max() + 1e-9)


def synthetic_noise(profile: str, seconds: float, sr: int = LIVE_INPUT_RATE, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    t = np.arange(n) / sr
    if profile == "compressor":
        hum = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((100, 200, 300, 400), start=1))
        x = 0.6 * hum / 2 + 0.5 * _pink(n, rng)
    elif profile == "impact_wrench":
        x = np.zeros(n)
        burst_env = np.zeros(n)
        pos = 0
        while pos < n:  # on/off trigger pattern: 0.4-1.2 s bursts every 1-3 s
            on = int(rng.uniform(0.4, 1.2) * sr)
            burst_env[pos : pos + on] = 1.0
            pos += on + int(rng.uniform(1.0, 3.0) * sr)
        ratchet = (np.sin(2 * np.pi * 45 * t) > 0.6).astype(float)  # ~45 Hz hammering
        x = burst_env * (0.7 * rng.standard_normal(n) * (0.4 + ratchet)) + 0.15 * _pink(n, rng)
    elif profile == "engine_idle":
        firing = sum(np.sin(2 * np.pi * f * t) / k for k, f in enumerate((28, 56, 84, 112), start=1))
        x = (0.7 + 0.3 * np.sin(2 * np.pi * 1.5 * t)) * firing / 2 + 0.25 * _pink(n, rng)
    elif profile == "workshop_mix":
        babble = np.convolve(rng.standard_normal(n), np.hanning(64), mode="same")
        babble *= 0.5 + 0.5 * np.abs(np.sin(2 * np.pi * 0.7 * t))
        x = (
            synthetic_noise("compressor", seconds, sr, seed + 1)
            + synthetic_noise("impact_wrench", seconds, sr, seed + 2)
            + synthetic_noise("engine_idle", seconds, sr, seed + 3)
            + 0.5 * babble / (np.abs(babble).max() + 1e-9)
        )
    else:
        raise ValueError(f"Unknown synthetic noise profile '{profile}' (choose from {SYNTHETIC_PROFILES})")
    x = np.asarray(x, dtype=np.float32)
    return x / (np.abs(x).max() + 1e-9) * 0.5


def load_noise(profile: str, seconds: float, sr: int = LIVE_INPUT_RATE, seed: int = 7) -> tuple[np.ndarray, str]:
    """Return (noise, source). Real recordings in evals/audio/noise/ win over synthetic profiles."""
    files = sorted(NOISE_DIR.glob(f"{profile}*.wav")) if profile != "real" else sorted(NOISE_DIR.glob("*.wav"))
    if files:
        rng = np.random.default_rng(seed)
        path = files[int(rng.integers(len(files)))]
        data, file_sr = read_wav(path)
        data = resample(data, file_sr, sr)
        n = int(seconds * sr)
        reps = int(np.ceil((n + len(data)) / max(len(data), 1)))
        tiled = np.tile(data, reps)
        start = int(rng.integers(0, max(1, len(data))))
        return tiled[start : start + n].astype(np.float32), f"recorded:{path.name}"
    if profile == "real":
        raise FileNotFoundError(f"No WAV files in {NOISE_DIR}; record workshop noise or use a synthetic profile")
    return synthetic_noise(profile, seconds, sr, seed), f"synthetic:{profile}"


def mix_at_snr(speech: np.ndarray, noise: np.ndarray, snr_db: float | None) -> np.ndarray:
    """Scale noise so that 10*log10(P_speech_active / P_noise) == snr_db. None = clean."""
    if snr_db is None:
        return speech
    noise = noise[: len(speech)]
    target_noise_rms = active_rms(speech, LIVE_INPUT_RATE) / (10 ** (snr_db / 20))
    mixed = speech + noise * (target_noise_rms / (rms(noise) + 1e-12))
    peak = np.abs(mixed).max()
    return mixed / peak * 0.95 if peak > 0.99 else mixed


def build_turn_audio(
    speech_16k: np.ndarray, snr_db: float | None, noise_profile: str, lead_s: float = 0.4, tail_s: float = 1.6, seed: int = 7
) -> tuple[np.ndarray, int, str]:
    """Noise lead-in + speech + noise tail (noise never stops in a real bay). Returns (audio, speech_end_index, source)."""
    lead, tail = int(lead_s * LIVE_INPUT_RATE), int(tail_s * LIVE_INPUT_RATE)
    padded = np.concatenate([np.zeros(lead, np.float32), speech_16k, np.zeros(tail, np.float32)])
    if snr_db is None:
        return padded, lead + len(speech_16k), "clean"
    noise, source = load_noise(noise_profile, len(padded) / LIVE_INPUT_RATE + 0.1, seed=seed)
    noise = noise[: len(padded)]
    gain = active_rms(speech_16k, LIVE_INPUT_RATE) / (10 ** (snr_db / 20)) / (rms(noise) + 1e-12)
    mixed = padded + noise * gain
    peak = np.abs(mixed).max()
    if peak > 0.99:
        mixed = mixed / peak * 0.95
    return mixed.astype(np.float32), lead + len(speech_16k), source


# --------------------------------------------------------------------------- speech


def recorded_path(case_id: str, slot: str) -> Path:
    return RECORDED_DIR / case_id / f"{slot}.wav"


async def speech_for(case_id: str, slot: str, text: str, mechanic: str, settings) -> tuple[np.ndarray, str]:
    """16 kHz float speech for an utterance and its source label."""
    rec = recorded_path(case_id, slot)
    if rec.exists():
        data, sr = read_wav(rec)
        return resample(data, sr, LIVE_INPUT_RATE), f"recorded:{rec.name}"
    voice = VOICES.get(mechanic, "Kore")
    key = hashlib.sha256(f"{settings.gemini_tts_model}|{voice}|{text}".encode()).hexdigest()[:20]
    cached = CACHE_DIR / f"{key}.wav"
    if not cached.exists():
        pcm = await synthesize(text, voice, settings)
        write_wav(cached, pcm, TTS_RATE)
    data, sr = read_wav(cached)
    return resample(data, sr, LIVE_INPUT_RATE), f"tts:{voice}"


async def synthesize(text: str, voice: str, settings) -> np.ndarray:
    from google import genai
    from google.genai import types

    import asyncio

    client = make_genai_client(settings)
    last_error: Exception | None = None
    for attempt in range(3):  # TTS occasionally stalls or returns no audio: bounded wait, then retry
        try:
            response = await asyncio.wait_for(client.aio.models.generate_content(
                model=settings.gemini_tts_model,
                contents=f"Say this naturally, like a busy Indian car mechanic talking while working: {text}",
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
                    ),
                ),
            ), TTS_TIMEOUT_S)
            part = response.candidates[0].content.parts[0]
            return np.frombuffer(part.inline_data.data, dtype=np.int16).astype(np.float32) / 32768.0
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            await asyncio.sleep(2 * (attempt + 1))
    raise RuntimeError(f"TTS failed after 3 attempts: {last_error}")


async def prefetch_speech(cases, settings, concurrency: int = 4) -> int:
    """Synthesise (and cache) every utterance before any Live session opens, so a slow TTS call never stalls a case."""
    import asyncio

    sem = asyncio.Semaphore(concurrency)
    jobs = []
    for case in cases:
        slots = [(f"turn{i}", t) for i, t in enumerate(case.turns, start=1)] + [("confirm", case.confirm), ("fallback", case.fallback)]
        jobs += [(case, slot, text) for slot, text in slots if text]

    async def one(case, slot, text):
        async with sem:
            await speech_for(case.id, slot, text, case.mechanic, settings)

    await asyncio.gather(*(one(*j) for j in jobs))
    return len(jobs)
