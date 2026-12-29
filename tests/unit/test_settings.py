import pytest

from app.settings import ConfigError, load_settings

PRINCIPAL = {"ALLOWED_PRINCIPAL_ID": "owner-id-123"}


def test_defaults_match_the_constraints():
    s = load_settings(PRINCIPAL)
    assert s.file_cap_bytes == 1_500_000_000
    assert s.job_folder_cap_bytes == 3_200_000_000
    assert s.job_timeout_seconds == 60 * 60
    assert s.file_lifetime_seconds == 60 * 60
    assert s.max_height == 1080
    assert s.mp3_bitrate_kbps == 192
    assert s.allowed_principal_id == "owner-id-123"
    assert s.data_dir


def test_overrides_from_environment():
    s = load_settings(
        {
            **PRINCIPAL,
            "MAX_FILE_BYTES": "1000",
            "MAX_JOB_FOLDER_BYTES": "2000",
            "JOB_TIMEOUT_SECONDS": "30",
            "FILE_LIFETIME_SECONDS": "40",
            "MAX_HEIGHT": "720",
            "MP3_BITRATE_KBPS": "128",
            "DATA_DIR": "/tmp/somewhere",
        }
    )
    assert (s.file_cap_bytes, s.job_folder_cap_bytes) == (1000, 2000)
    assert (s.job_timeout_seconds, s.file_lifetime_seconds) == (30, 40)
    assert (s.max_height, s.mp3_bitrate_kbps) == (720, 128)
    assert str(s.data_dir) == "/tmp/somewhere"


def test_neither_principal_nor_anonymous_fails_closed():
    with pytest.raises(ConfigError):
        load_settings({})


def test_blank_principal_counts_as_not_set():
    with pytest.raises(ConfigError):
        load_settings({"ALLOWED_PRINCIPAL_ID": "   "})


def test_anonymous_mode_has_no_principal():
    assert load_settings({"ALLOW_ANONYMOUS": "true"}).allowed_principal_id is None
    assert load_settings({"ALLOW_ANONYMOUS": "TRUE"}).allowed_principal_id is None


@pytest.mark.parametrize("value", ["1", "yes", "false", "", "truee"])
def test_only_true_enables_anonymous(value):
    with pytest.raises(ConfigError):
        load_settings({"ALLOW_ANONYMOUS": value})


def test_principal_wins_over_anonymous():
    s = load_settings({**PRINCIPAL, "ALLOW_ANONYMOUS": "true"})
    assert s.allowed_principal_id == "owner-id-123"


def test_principal_is_stripped():
    assert load_settings({"ALLOWED_PRINCIPAL_ID": "  abc "}).allowed_principal_id == "abc"


@pytest.mark.parametrize("value", ["abc", "0", "-5", "1.5", "", "  "])
def test_bad_numbers_raise_naming_the_variable(value):
    with pytest.raises(ConfigError) as exc:
        load_settings({**PRINCIPAL, "MAX_HEIGHT": value})
    assert "MAX_HEIGHT" in str(exc.value)


def test_config_error_does_not_echo_the_principal():
    with pytest.raises(ConfigError) as exc:
        load_settings({**PRINCIPAL, "MAX_HEIGHT": "bad"})
    assert "owner-id-123" not in str(exc.value)


def test_settings_are_frozen():
    s = load_settings(PRINCIPAL)
    with pytest.raises(AttributeError):
        s.max_height = 1  # type: ignore[misc]
