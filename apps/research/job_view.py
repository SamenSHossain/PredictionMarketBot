"""Read only the job fields displayed by the local research dashboard."""

from urllib.parse import parse_qs

from redis import Redis
from redis.backoff import NoBackoff
from redis.exceptions import RedisError
from redis.retry import Retry

from apps.backend.worker import JOB_STATES, Queue, worker_active
from apps.backend.scheduled_worker import display_status

VISIBLE_FIELDS = ('id', 'state', 'queued_at', 'started_at', 'finished_at', 'attempts', 'cases', 'report', 'error')


def job_query(query):
    values = parse_qs(query, keep_blank_values=True, max_num_fields=2)
    if set(values) - {'state', 'cursor'} or any(len(items) != 1 for items in values.values()):
        raise ValueError('Invalid jobs query')
    state = values.get('state', [None])[0]
    cursor = values.get('cursor', ['0'])[0]
    if state is not None and state not in JOB_STATES:
        raise ValueError('Invalid job state')
    if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 20 or int(cursor) >= 2**64:
        raise ValueError('Invalid jobs cursor')
    return int(cursor), state


class JobView:
    def __init__(self, root, namespace, port):
        self.root = root
        self.namespace = namespace
        self.port = port

    def page(self, query):
        try:
            cursor, state = job_query(query)
        except ValueError:
            return 400, {'error': 'Invalid job state or cursor'}
        try:
            with Redis(host='127.0.0.1', port=self.port, decode_responses=True,
                       socket_connect_timeout=0.5, socket_timeout=0.5,
                       retry=Retry(NoBackoff(), 0)) as redis:
                queue = Queue(redis, self.namespace, self.root, bind=False)
                health = queue.health()
                page = queue.jobs_page(cursor, 25, state)
        except (RedisError, OSError, ValueError, KeyError, TypeError):
            try:
                running = worker_active(self.root.resolve())
            except OSError:
                running = None
            return 503, {'error': 'Research queue unavailable. Check Redis and the worker settings.',
                         'checkpoint': display_status(self.root, self.namespace, running)}
        jobs = [{key: job[key] for key in VISIBLE_FIELDS if key in job} for job in page['jobs']]
        return 200, {**page, 'jobs': jobs, 'queue': health,
                     'checkpoint': display_status(self.root, self.namespace, health['worker_lock_held'])}
