"""Offline checks for the per-arm rack playback files."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

from src.devices.robots.tianji.rack_fmv import (  # noqa: E402
    FMV_HZ,
    PLAYBACK_HZ,
    resample_fmv,
    write_fmv,
)


def test_upsampling_preserves_all_knots_and_playback_duration():
    points = np.linspace(-0.00123456, 0.01543218, 308)[:, None] * np.arange(-3, 4)
    dense = resample_fmv(points.tolist())
    assert (PLAYBACK_HZ, FMV_HZ) == (50, 500)
    assert dense.shape == (3071, 7)
    assert (len(dense) - 1) / FMV_HZ == (len(points) - 1) / PLAYBACK_HZ
    np.testing.assert_allclose(dense[::10], points, atol=5e-7, rtol=0)
    assert np.array_equal(dense, np.round(dense, 6))


def test_upsampling_limits_acceleration_and_does_not_overshoot_at_stops_or_reversals():
    # A linear resampler would create 500 Hz velocity steps at the knots.
    q = np.array([0, 1, 2, 2, 1, 0.9, 1.1, 1.2, 2, 1, 1], dtype=float)[:, None]
    points = q * np.linspace(-0.03, 0.03, 7)
    dense = resample_fmv(points)
    blocks = np.diff(dense, axis=0).reshape(len(points) - 1, 10, 7)
    assert np.all(np.sign(np.diff(points, axis=0))[:, None] * blocks >= 0)
    assert np.all(blocks[2] == 0) and np.all(blocks[-1] == 0)
    assert np.max(abs(blocks[0, 0])) < np.max(abs(blocks[0])) / 4
    acceleration = (
        np.diff(
            dense,
            n=2,
            axis=0,
            prepend=dense[:1],
            append=dense[-1:],
        )
        * FMV_HZ**2
    )
    limit = np.max(abs(np.diff(points, n=2, axis=0)), axis=0) * 100**2
    assert np.all(np.max(abs(acceleration), axis=0) <= limit + 0.5)


def test_both_arms_publish_separate_files_and_replace_in_place(tmp_path):
    cache = tmp_path / "runtime" / "pvt_cache"
    left = resample_fmv(np.arange(42).reshape(6, 7) / 123)
    right = -left
    with ThreadPoolExecutor(max_workers=2) as pool:
        left_write = pool.submit(write_fmv, cache, "A", left)
        right_write = pool.submit(write_fmv, cache, "B", right)
        first, second = left_write.result(), right_write.result()
    assert first == cache / "left.fmv" and second == cache / "right.fmv"
    assert first.read_bytes().startswith(
        b"PoinType=9@51\nZ 0.000000$A 0.008130$B 0.016260$C 0.024390$"
        b"U 0.032520$V 0.040650$W 0.048780$X 0.000000$Y 0.000000$\n"
    )
    original = second.read_bytes()
    assert write_fmv(cache, "A", right) == first
    assert first.read_bytes() == second.read_bytes() == original
    assert set(cache.iterdir()) == {first, second}


def test_generated_fmv_matches_sdk_reader_and_recording_format(tmp_path):
    sdk = pytest.importorskip("tj_robot_proj")
    from tj_robot_proj.native.txt2fmv_tranformer import format_fmv_line

    dense = resample_fmv(np.linspace(-1.00000023, 0.888999, 42).reshape(-1, 7))
    path = write_fmv(tmp_path, "A", dense)
    first, last, size = sdk.RobotClient._validate_fmv_trajectory(path, sdk.Arm.LEFT)
    assert (first, last, size) == (tuple(dense[0]), tuple(dense[-1]), len(dense))
    assert path.read_bytes().splitlines(keepends=True)[1:] == [
        format_fmv_line(row).encode("ascii") for row in dense
    ]


def test_failed_replace_keeps_last_file_and_cleans_staging_file(tmp_path, monkeypatch):
    dense = resample_fmv(np.ones((6, 7)))
    target = write_fmv(tmp_path, "B", dense)
    old = target.read_bytes()

    def fail(path, destination):
        assert destination == target and path.parent == target.parent and path.read_bytes() != old
        raise OSError("replace failed")

    monkeypatch.setattr(Path, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        write_fmv(tmp_path, "B", -dense)
    assert list(tmp_path.iterdir()) == [target] and target.read_bytes() == old


@pytest.mark.parametrize("invalid", [np.ones((1, 7)), np.zeros((5, 6)), np.full((8, 7), np.nan)])
def test_bad_samples_never_publish(tmp_path, invalid):
    with pytest.raises(ValueError):
        resample_fmv(invalid)
    with pytest.raises(ValueError):
        write_fmv(tmp_path, "A", invalid)
    assert not list(tmp_path.iterdir())


def test_write_rejects_values_that_would_implicitly_change_during_encoding(tmp_path):
    with pytest.raises(ValueError, match="文件精度"):
        write_fmv(tmp_path, "A", np.full((11, 7), 0.00000045))
    assert not list(tmp_path.iterdir())


def test_invalid_arm_cannot_write_a_file(tmp_path):
    with pytest.raises(ValueError):
        write_fmv(tmp_path, "../unsafe", np.ones((10, 7)))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("link_directory", [False, True])
def test_cannot_overwrite_a_recording_via_symlink(tmp_path, link_directory):
    recording = tmp_path / "recordings" / "left.fmv"
    recording.parent.mkdir()
    recording.write_bytes(b"manual recording")
    cache = tmp_path / "cache"
    try:
        if link_directory:
            cache.symlink_to(recording.parent, target_is_directory=True)
        else:
            cache.mkdir()
            (cache / "left.fmv").symlink_to(recording)
    except OSError:
        pytest.skip("symlinks unavailable on this installation")
    with pytest.raises(ValueError):
        write_fmv(cache, "A", np.ones((6, 7)))
    assert recording.read_bytes() == b"manual recording"
