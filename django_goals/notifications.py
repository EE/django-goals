import uuid

import psycopg
from django.db import connections


def notify_goal_progress(goal_id: uuid.UUID, state: str) -> None:
    """
    Notify that the goal has changed its state.
    """
    with connections['default'].cursor() as cursor:
        channel = get_goal_progress_channel(goal_id)
        cursor.execute(f"NOTIFY {channel}, %s", [
            state,
        ])


def listen_goal_progress(goal_id: uuid.UUID) -> None:
    """
    Listen for goal progress notifications.
    """
    with connections['default'].cursor() as cursor:
        channel = get_goal_progress_channel(goal_id)
        cursor.execute(f'LISTEN {channel}')


def get_goal_progress_channel(goal_id: uuid.UUID) -> str:
    """
    Get the channel name for goal progress notifications.
    """
    return f'goal_progress_{goal_id.hex}'


def wait() -> psycopg.Notify:
    """
    Wait for a goal progress notification.
    """
    pg_conn = connections['default'].connection
    assert isinstance(pg_conn, psycopg.Connection)
    notification_generator = pg_conn.notifies()
    for notification in notification_generator:
        notification_generator.close()
    return notification
