from enum import StrEnum


class ErrorCode(StrEnum):
    BLOCKED = "blocked"
    PRIVATE_OR_LOGIN = "private_or_login"
    UNAVAILABLE = "unavailable"
    LIVE = "live"
    PLAYLIST = "playlist"
    DRM = "drm"
    NO_AUDIO = "no_audio"
    TOO_LARGE = "too_large"
    UNSUPPORTED_SITE = "unsupported_site"
    ADDRESS_NOT_ALLOWED = "address_not_allowed"
    TIMEOUT = "timeout"
    FAILED = "failed"


MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.BLOCKED: ("The site refuses this server's address. Trying again later may help."),
    ErrorCode.PRIVATE_OR_LOGIN: "This video is private or needs a login.",
    ErrorCode.UNAVAILABLE: (
        "This video is not available, or not in a supported quality. It may have been removed."
    ),
    ErrorCode.LIVE: "Live and upcoming streams are not supported.",
    ErrorCode.PLAYLIST: "This link is a playlist. Paste the link of a single video.",
    ErrorCode.DRM: "This video is copy-protected and cannot be downloaded.",
    ErrorCode.NO_AUDIO: "No sound was found in this video, so it cannot be saved as MP3.",
    ErrorCode.TOO_LARGE: "This video is too large to download.",
    ErrorCode.UNSUPPORTED_SITE: (
        "No supported video was found at this link. Paste the http or https link of a video page."
    ),
    ErrorCode.ADDRESS_NOT_ALLOWED: "This link points to a private or internal address.",
    ErrorCode.TIMEOUT: "The download took too long and was stopped.",
    ErrorCode.FAILED: "The download failed. Please try again.",
}


class DownloadError(Exception):
    """Carries only a code. Details such as URLs must never be attached."""

    def __init__(self, code: ErrorCode):
        self.code = code
        self.message = MESSAGES[code]
        super().__init__(self.message)

    def __reduce__(self):
        # The default would replay the message, which is not a valid code.
        return (DownloadError, (self.code,))
