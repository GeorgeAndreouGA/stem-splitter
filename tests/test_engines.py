"""The chunking and reconstruction maths, checked with stand-in networks."""

import os
from pathlib import Path

import numpy as np
import pytest

from app.separate import Htdemucs, Spleeter


def collect(engine, mix):
    out: dict = {}
    fractions: list = []

    def sink(start, blocks):
        for name, block in blocks.items():
            done = sum(len(b) for b in out.get(name, []))
            assert start == done, "blocks must arrive in order without gaps"
            out.setdefault(name, []).append(np.array(block))

    engine.split(mix, sink, fractions.append)
    assert fractions[-1] == pytest.approx(1.0) and fractions == sorted(fractions)
    return {name: np.concatenate(blocks) for name, blocks in out.items()}


def noise(frames, seed=0):
    return (np.random.default_rng(seed).standard_normal((frames, 2)) * 0.1).astype(np.float32)


@pytest.mark.parametrize("frames", [1, 999, 1000, 1001, 1500, 7499, 7500, 12345])
def test_demucs_overlap_add_puts_every_sample_back_in_place(frames):
    def keep_drums(piece):
        silent = np.zeros_like(piece)
        return np.stack([piece, silent, silent, silent])

    mix = noise(frames) + 0.05  # a DC offset exercises the normalisation
    out = collect(Htdemucs(Path(), run=keep_drums, segment=1000), mix)
    assert len(out["drums"]) == frames
    np.testing.assert_allclose(out["drums"], mix, atol=1e-6)


@pytest.mark.parametrize("frames", [100, 4096, 521216, 521217, 524288, 1_100_000])
def test_spleeter_stems_add_back_up_to_the_mix(frames):
    rng = np.random.default_rng(1)

    def any_estimate(stem, magnitude):
        return (magnitude * rng.uniform(0.1, 1.0)).astype(np.float32)

    mix = noise(frames)
    out = collect(Spleeter(Path(), run=any_estimate), mix)
    assert {len(v) for v in out.values()} == {frames}
    np.testing.assert_allclose(sum(out.values()), mix, atol=2e-5)


def test_spleeter_survives_a_network_returning_nan():
    def one_bad_network(stem, magnitude):
        estimate = magnitude * 0.5
        if stem == "bass":
            estimate[:, :, 10:20, 90:130] = np.nan
            estimate[:, :, 30, 5] = np.inf
        return estimate.astype(np.float32)

    mix = noise(100_000)
    out = collect(Spleeter(Path(), run=one_bad_network), mix)
    assert all(np.isfinite(stem).all() for stem in out.values())
    np.testing.assert_allclose(sum(out.values()), mix, atol=2e-5)


MODELS = Path(os.environ.get("MODELS_DIR", "/models"))


@pytest.mark.skipif(not (MODELS / "htdemucs.onnx").is_file(), reason="models not downloaded")
@pytest.mark.parametrize("engine", [
    lambda: Spleeter(MODELS / "spleeter", 4), lambda: Htdemucs(MODELS / "htdemucs.onnx", 4)])
def test_real_models_produce_four_stems_of_the_right_length(engine):
    mix = noise(44100 * 9)
    out = collect(engine(), mix)
    assert set(out) == {"vocals", "drums", "bass", "other"}
    for stem in out.values():
        assert stem.shape == mix.shape and np.isfinite(stem).all()
