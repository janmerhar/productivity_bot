from collections.abc import Callable
from datetime import timedelta

from pymongo.collection import Collection


RETRY_DELAYS = (30, 60, 120)


def send_delivery(
    send: Callable[[dict, dict], int], subscription: dict, build_event: Callable[[], dict],
) -> int:
    try:
        return send(subscription, build_event())
    except OSError:
        return 503
    except ValueError:
        return 400


def retry_delay(status: int, attempt: int) -> timedelta | None:
    if (status in (408, 429) or 500 <= status < 600) and attempt < len(RETRY_DELAYS):
        return timedelta(seconds=RETRY_DELAYS[attempt])
    return None


def delete_subscription(collection: Collection, owner, subscription: dict) -> None:
    collection.delete_one({
        "_id": owner, "subscription_id": subscription["_id"],
        "generation": subscription["generation"],
    })
