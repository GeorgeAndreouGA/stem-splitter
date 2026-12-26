import numpy as np
import pytest

from app import analyze
from app.config import available_cpus, normalize_base_path

RATE = analyze.RATE


def clicks(bpm, seconds=40):
    out = np.zeros(RATE * seconds, np.float32)
    burst = np.random.default_rng(0).standard_normal(400).astype(np.float32)
    burst *= np.linspace(1, 0, 400, dtype=np.float32)
    for beat in np.arange(0, seconds - 1, 60 / bpm):
        at = int(beat * RATE)
        out[at : at + 400] += burst
    return out


def chords(*groups, seconds=4):
    time = np.arange(RATE * seconds) / RATE
    out = []
    for notes in groups:
        out.append(sum(np.sin(2 * np.pi * 440 * 2 ** ((n - 69) / 12) * time) for n in notes))
    return np.concatenate(out).astype(np.float32) / 4


@pytest.mark.parametrize("bpm", [90, 100, 122, 128, 140, 174])
def test_tempo_of_a_steady_beat(bpm):
    assert analyze.tempo(clicks(bpm)) == pytest.approx(bpm, abs=0.3)


def test_no_tempo_for_silence():
    assert analyze.tempo(np.zeros(RATE * 30, np.float32)) is None


@pytest.mark.parametrize("progression, expected", [
    # I IV V I in C, and i iv V i in A minor (MIDI note numbers)
    (([48, 60, 64, 67], [53, 60, 65, 69], [55, 62, 67, 71], [48, 60, 64, 67]), ("C", "8B")),
    (([45, 60, 64, 69], [50, 62, 65, 69], [52, 64, 68, 71], [45, 60, 64, 69]), ("Am", "8A")),
])
def test_key_of_a_simple_progression(progression, expected):
    assert analyze.key(chords(*progression)) == expected


def test_camelot_wheel():
    majors = [analyze.camelot(t, False) for t in range(12)]
    assert majors == ["8B", "3B", "10B", "5B", "12B", "7B", "2B", "9B", "4B", "11B", "6B", "1B"]
    assert analyze.camelot(9, True) == "8A"
    assert analyze.camelot(6, True) == "11A"


@pytest.mark.parametrize("raw, expected", [
    ("", ""), ("/", ""), ("example", "/example"), ("/example/", "/example"), ("//a//b", "/a/b")])
def test_base_path(raw, expected):
    assert normalize_base_path(raw) == expected


@pytest.mark.parametrize("raw", ["/a b", "/a?b", '/a"><script>', "/..", "/a/./b", "/a;b"])
def test_base_path_rejects_anything_that_could_escape_the_page(raw):
    with pytest.raises(ValueError):
        normalize_base_path(raw)


def test_thread_count_follows_the_container_limit(tmp_path):
    limit = tmp_path / "cpu.max"
    limit.write_text("200000 100000\n")
    assert available_cpus(limit) <= 2
    limit.write_text("50000 100000\n")
    assert available_cpus(limit) == 1
    limit.write_text("max 100000\n")
    assert available_cpus(limit) >= 1
