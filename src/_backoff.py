import logging
import threading
import time


class BackoffSession:
    """Exponential back-off with a cap, for YouTube/AcoustID rate-limit and block responses.

    Waits: 60, 120, 240, 480, 900 (cap). After 5 consecutive triggers the session
    is exhausted and further calls raise BackoffExhausted. A success resets the
    count. The wait is interruptible: if the stop event is set during the wait,
    BackoffStopped is raised immediately.
    """

    INITIAL_WAIT = 60
    MAX_WAIT = 900
    MAX_ATTEMPTS = 5

    def __init__(self, stop_event: threading.Event, logger: logging.Logger = None):
        self._stop_event = stop_event
        self._logger = logger or logging.getLogger()
        self._consecutive = 0

    @property
    def exhausted(self):
        return self._consecutive >= self.MAX_ATTEMPTS

    def wait(self):
        """Classify an exception as a rate-limit/block trigger.

        Returns True and waits if the exception should trigger back-off.
        Returns False if it should not (caller handles it normally).
        Raises BackoffExhausted if the session has given up.
        Raises BackoffStopped if the user pressed Stop during the wait.
        """
        if self._consecutive >= self.MAX_ATTEMPTS:
            raise BackoffExhausted(
                f"YouTube/AcoustID is blocking after {self.MAX_ATTEMPTS} consecutive triggers"
            )

        self._consecutive += 1
        wait_time = min(self.INITIAL_WAIT * (2 ** (self._consecutive - 1)), self.MAX_WAIT)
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
        """Check if an exception is a rate-limit or bot-block trigger."""
        msg = str(exc)
        return (
            "429" in msg
            or "Sign in to confirm you're not a bot" in msg
            or "HTTP Error 429" in msg
        )


class BackoffExhausted(Exception):
    """Raised when the back-off session has given up after MAX_ATTEMPTS consecutive triggers."""
    pass


class BackoffStopped(Exception):
    """Raised when the user pressed Stop during a back-off wait."""
    pass
