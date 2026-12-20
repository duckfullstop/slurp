import multiprocessing
import os

bind = f"[::]:{os.getenv('PORT', '8000')}"
accesslog = "-"
access_log_format = (
    "%(h)s %(l)s %(u)s %(t)s '%(r)s' %(s)s %(b)s '%(f)s' '%(a)s' in %(D)sµs"
)

workers = int(os.getenv("WEB_CONCURRENCY", multiprocessing.cpu_count() * 2))
threads = int(os.getenv("PYTHON_MAX_THREADS", 1))

# The /api/v1/events SSE endpoint holds a connection open for the life of the client. With the
# default sync worker each of those pins an entire worker (starving normal requests, and being
# killed by WORKER TIMEOUT). gevent workers multiplex idle connections cooperatively instead.
worker_class = "gevent"
worker_connections = int(os.getenv("WEB_WORKER_CONNECTIONS", 1000))

reload = bool(os.getenv("WEB_RELOAD", False))

timeout = int(os.getenv("WEB_TIMEOUT", 120))
