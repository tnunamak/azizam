"""Streaming resampling of mono s16le PCM, in pure Python.

The realtime transcription session resamples what a dictation app sends (24 kHz by the OpenAI contract) to the 16 kHz an
engine wants. ``LinearResampler`` is the simple, testable seam: linear interpolation with the state kept between calls,
so chunked input gives the same samples as the whole signal at once. It has no anti-alias filter. The design swaps in
``soxr`` behind the same two names (``make_resampler`` and the ``process`` method) in the VAD slice.
"""

from __future__ import annotations

import sys
from array import array
from typing import Protocol


class Resampler(Protocol):
    def process(self, pcm: bytes) -> bytes: ...


class _Identity:
    def process(self, pcm: bytes) -> bytes:
        return pcm


class LinearResampler:
    """Output sample ``j`` sits at input position ``j * src / dst``; positions between samples are interpolated."""

    def __init__(self, src: int, dst: int) -> None:
        if src <= 0 or dst <= 0:
            raise ValueError("sample rates must be positive")
        self.src, self.dst = src, dst
        self._next = 0          # index of the next output sample
        self._consumed = 0      # global index of the first sample of ``_tail``
        self._skip = 0          # input samples still to come that no later output reads
        self._tail = array("h")  # input samples from index ``_consumed`` on that a later output may still read

    def process(self, pcm: bytes) -> bytes:
        samples = array("h")
        samples.frombytes(pcm[: len(pcm) - len(pcm) % 2])
        if sys.byteorder == "big":
            samples.byteswap()
        if self._skip:
            dropped = min(self._skip, len(samples))
            del samples[:dropped]
            self._skip -= dropped
            self._consumed += dropped
        self._tail.extend(samples)
        total = self._consumed + len(self._tail)
        out = array("h")
        src, dst, tail, consumed = self.src, self.dst, self._tail, self._consumed
        j = self._next
        while True:
            position, remainder = divmod(j * src, dst)
            if position + 1 >= total:
                break
            low = tail[position - consumed]
            out.append(low if remainder == 0 else low + ((tail[position - consumed + 1] - low) * remainder) // dst)
            j += 1
        self._next = j
        wanted = (j * src) // dst - consumed  # the next output reads from this tail index on
        if wanted <= len(self._tail):
            del self._tail[:wanted]
            self._consumed += wanted
        else:                                  # it reads a sample that has not arrived: drop the tail and the gap
            self._skip = wanted - len(self._tail)
            self._consumed += len(self._tail)
            del self._tail[:]
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()


def make_resampler(src: int, dst: int) -> Resampler:
    return _Identity() if src == dst else LinearResampler(src, dst)
