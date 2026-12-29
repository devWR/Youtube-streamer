"""--require-media keeps the image build from passing without its ffmpeg tests."""

from pathlib import Path

import pytest

pytest_plugins = "pytester"

MEDIA = "import pytest\npytestmark = pytest.mark.media\n"


@pytest.fixture
def run(pytester, monkeypatch):
    pytester.makeconftest((Path(__file__).parent / "conftest.py").read_text())
    pytester.makeini("[pytest]\nmarkers = media: needs ffmpeg installed")

    def run(code, *options, ffmpeg):
        if ffmpeg:
            for name in ("ffmpeg", "ffprobe"):
                tool = pytester.path / name
                tool.write_text("#!/bin/sh\n")
                tool.chmod(0o755)
        monkeypatch.setenv("PATH", str(pytester.path))
        pytester.makepyfile(code)
        return pytester.runpytest_inprocess(*options)

    return run


def test_media_tests_are_skipped_without_ffmpeg(run):
    result = run(MEDIA + "def test_a(): pass", ffmpeg=False)
    result.assert_outcomes(skipped=1)
    assert result.ret == 0


@pytest.mark.parametrize(
    ("test", "ffmpeg"),
    [("def test_a(): pass", False), ("def test_a(): pytest.skip('other reason')", True)],
    ids=["no ffmpeg", "skipped inside the test"],
)
def test_required_media_tests_must_not_be_skipped(test, ffmpeg, run):
    result = run(MEDIA + test, "--require-media", ffmpeg=ffmpeg)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert result.parseoutcomes().get("skipped", 0) == 0


def test_required_media_tests_must_exist(run):
    result = run("def test_a(): pass", "--require-media", ffmpeg=True)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*no media tests were collected*"])


def test_required_media_tests_that_ran_are_enough(run):
    code = MEDIA + "def test_a(): pass"
    result = run(code, "--require-media", ffmpeg=True)
    result.assert_outcomes(passed=1)
    assert result.ret == 0
