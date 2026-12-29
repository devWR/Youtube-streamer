import pickle

from app.errors import MESSAGES, DownloadError, ErrorCode

CODES = {
    "blocked",
    "private_or_login",
    "unavailable",
    "live",
    "playlist",
    "drm",
    "no_audio",
    "too_large",
    "unsupported_site",
    "address_not_allowed",
    "timeout",
    "failed",
}


def test_codes_are_the_agreed_ones():
    assert {c.value for c in ErrorCode} == CODES


def test_every_code_has_a_plain_message():
    for code in ErrorCode:
        assert MESSAGES[code].strip()
        assert "://" not in MESSAGES[code]


def test_blocked_message_mentions_address_and_retry():
    text = MESSAGES[ErrorCode.BLOCKED].lower()
    assert "address" in text
    assert "later" in text


def test_no_audio_message_names_the_reason():
    text = MESSAGES[ErrorCode("no_audio")]
    assert text.startswith("No sound was found in this video")
    assert "MP3" in text


def test_download_error_carries_code_and_message():
    err = DownloadError(ErrorCode.TIMEOUT)
    assert err.code is ErrorCode.TIMEOUT
    assert err.message == MESSAGES[ErrorCode.TIMEOUT]
    assert str(err) == MESSAGES[ErrorCode.TIMEOUT]


def test_str_never_contains_a_url():
    err = DownloadError(ErrorCode.FAILED)
    assert "://" not in str(err)
    assert "://" not in repr(err)


def test_download_error_survives_pickling():
    err = pickle.loads(pickle.dumps(DownloadError(ErrorCode.BLOCKED)))
    assert isinstance(err, DownloadError)
    assert err.code is ErrorCode.BLOCKED
    assert str(err) == MESSAGES[ErrorCode.BLOCKED]
