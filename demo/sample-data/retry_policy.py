"""Chính sách thử lại khi gọi NATS trong Dispatch Service."""
import random
import time


def backoff_delays(attempts: int = 5, base: float = 0.2, cap: float = 5.0):
    """Trả về các khoảng chờ exponential backoff có jitter."""
    for attempt in range(attempts):
        yield min(cap, base * 2 ** attempt) * random.uniform(0.5, 1.0)


def publish_with_retry(client, subject: str, payload: bytes) -> None:
    """Gửi tin lên NATS, thử lại tối đa 5 lần trước khi báo lỗi."""
    last_error = None
    for delay in backoff_delays():
        try:
            client.publish(subject, payload)
            return
        except ConnectionError as error:
            last_error = error
            time.sleep(delay)
    raise RuntimeError(f"NATS publish failed for {subject}") from last_error
