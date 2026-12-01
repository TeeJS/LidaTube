import logging
import threading


class BackoffSession:
    """Exponential back-off with a cap, for rate-limit and bot-block responses.

    Waits: 60, 120, 240, 480, 900 (cap). After 5 consecutive triggers the session
    is exhausted and further calls raise BackoffExhausted. A success resets the
    count. The wait is interruptible: if the stop event is set during the wait,
    BackoffStopped is raised immediately.

    Count semantics: 5 waits happen (60, 120, 240, 480, 900), the 6th trigger
    raises BackoffExhausted. This matches the charter: "after 5 back-offs in a
    row, the session stops."
    """

    INITIAL_WAIT = 60
    MAX_WAIT = 900
    MAX_ATTEMPTS = 5

    def __init__(
        self,
        stop_event: threading.Event,
        logger: logging.Logger = None,
        exhausted_message: str = "The service is blocking after repeated rate-limit responses",
    ):
        self._stop_event = stop_event
        self._logger = logger or logging.getLogger()
        self._consecutive = 0
        self._exhausted_message = exhausted_message

    @property
    def exhausted(self):
        return self._consecutive >= self.MAX_ATTEMPTS

    def wait(self, exc: Exception = None):
        """Wait with exponential back-off after a rate-limit trigger.

        Args:
            exc: The exception that triggered the back-off, logged for context.

        Raises BackoffExhausted if the session has already given up.
        Raises BackoffStopped if the user pressed Stop during the wait.
        """
        if self._consecutive >= self.MAX_ATTEMPTS:
            raise BackoffExhausted(
                f"{self._exhausted_message} ({self.MAX_ATTEMPTS} consecutive triggers)"
            )

        self._consecutive += 1
        wait_time = min(self.INITIAL_WAIT * (2 ** (self._consecutive - 1)), self.MAX_WAIT)
        if exc is not None:
            self._logger.warning(
                f"Back-off trigger {self._consecutive}/{self.MAX_ATTEMPTS}, waiting {wait_time}s ({exc})"
            )
        else:
            self._logger.warning(
                f"Back-off trigger {self._consecutive}/{self.MAX_ATTEMPTS}, waiting {wait_time}s"
            )
        stopped = self._stop_event.wait(wait_time)
        if stopped:
            raise BackoffStopped("Back-off wait interrupted by Stop")

    def success(self):
        """Reset the consecutive count after a successful call."""
        self._consecutive = 0

    def is_rate_limit_error(self, exc: Exception) -> bool:
        """Check if an exception is a rate-limit or bot-block trigger.

        Matches the real error shapes from our pinned dependencies:
        - yt-dlp 2026.11.23, networking/exceptions.py L63:
          'HTTP Error 429: Too Many Requests'
        - ytmusicapi 1.11.5, ytmusic.py L241:
          'Server returned HTTP 429: Too Many Requests.'
        - YouTube playability message (passed through by yt-dlp), with a
          curly apostrophe (U+2019) normalised to straight before matching:
          'Sign in to confirm you\u2019re not a bot'
        - requests.HTTPError (Bandcamp, AcoustID):
          exc.response.status_code == 429
        """
        # requests.HTTPError: check status_code directly when available
        response = getattr(exc, "response", None)
        if response is not None and getattr(response, "status_code", None) == 429:
            return True

        msg = str(exc)
        # Normalise curly apostrophe (U+2019) to straight so the YouTube
        # playability message matches regardless of which apostrophe YouTube sent.
        msg = msg.replace("\u2019", "'").lower()
        return (
            "http error 429" in msg       # yt-dlp: 'HTTP Error 429: Too Many Requests'
            or "http 429" in msg          # ytmusicapi: 'Server returned HTTP 429: ...'
            or "confirm you're not a bot" in msg  # YouTube playability (curly -> straight)
        )

    def run(self, fn, *args, **kwargs):
        """Call fn(*args, **kwargs) with back-off retry on rate-limit errors.

        On success: calls success() and returns the result.
        On a rate-limit error: waits and retries.
        On any other error: re-raises unchanged.
        Raises BackoffExhausted / BackoffStopped as appropriate.
        """
        while True:
            try:
                result = fn(*args, **kwargs)
                self.success()
                return result
            except (BackoffExhausted, BackoffStopped):
                raise
            except Exception as exc:
                if self.is_rate_limit_error(exc):
                    self.wait(exc)
                else:
                    raise


class BackoffExhausted(Exception):
    """Raised when the back-off session has given up after MAX_ATTEMPTS consecutive triggers."""
    pass


class BackoffStopped(Exception):
    """Raised when the user pressed Stop during a back-off wait."""
    pass
