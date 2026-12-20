import json
import os
import tomllib

from celery import Celery
from flask import Flask, request, stream_with_context
from flask_sse import Message, sse
from flask_vite import Vite

from slurp.api import api_blueprint
from slurp.db import bind_redis
from slurp.fetchers import fetcher_manager
from slurp.flask_task import FlaskTask as _FlaskTask
from slurp.helpers import format_duration
from slurp.routes import main_blueprint
from slurp.tasks import _init_periodic_tasks


def __celery_init_app(app: Flask) -> Celery:
    # Celery's worker pool needs to be able to pickle the Celery app (including task_cls) when
    # using the "spawn" process start method - a class nested inside this function is a local
    # object and can't be pickled, so FlaskTask has to live at module scope instead. The Flask
    # app is set as a class attribute rather than captured in a closure: Celery.__reduce__
    # rebuilds a brand new Celery app from a fixed set of constructor kwargs on unpickling, so
    # anything hung off the app instance itself (e.g. celery_app.flask_app) would be dropped.
    # Resolving _FlaskTask by reference instead forces each spawned worker process to re-import
    # this module, which re-runs create_app() (see make_celery.py) and sets this fresh.
    _FlaskTask.flask_app = app

    celery_app = Celery(
        app.name,
        task_cls=_FlaskTask,
        broker=app.config["REDIS_URL"],
        result_backend=app.config["REDIS_URL"],
    )
    celery_app.config_from_object(app.config["CELERY"])
    celery_app.set_default()
    app.extensions["celery"] = celery_app

    # Create task routes
    celery_app.conf.task_routes = {
        # Fetch tasks should take place in their own queue, as they can be quite lengthy.
        "slurp.fetch": {"queue": "fetch"}
    }

    # Bind periodic tasks
    celery_app.on_after_configure.connect(_init_periodic_tasks)
    return celery_app


def __register_sse_stream(app: Flask) -> None:
    """
    flask-sse's own stream view (registered below as the "sse" blueprint, kept for backwards
    compatibility with the legacy Jinja templates) blocks on Redis pubsub.listen() before it
    yields anything, which means a WSGI server won't flush the response - not even the headers -
    until the first event is published. Any client that connects before that happens sees what
    looks like a hung connection. This is the same stream, just with an SSE comment yielded
    immediately to force the response to flush straight away - use this for new clients.
    """

    @app.route("/api/v1/events")
    def live_events():
        channel = request.args.get("channel") or "sse"

        @stream_with_context
        def generator():
            yield ": connected\n\n"
            # Not sse.messages(): that blocks indefinitely in pubsub.listen(), so a dead client
            # is never noticed until the next event. Polling with a timeout lets us emit an SSE
            # comment as a keepalive - proxies don't idle out the stream, and the write to a
            # closed socket raises, which tears down the generator and frees the connection.
            pubsub = sse.redis.pubsub()
            pubsub.subscribe(channel)
            try:
                while True:
                    pubsub_message = pubsub.get_message(
                        ignore_subscribe_messages=True, timeout=app.config["SSE_KEEPALIVE_SECONDS"]
                    )
                    if pubsub_message is None:
                        yield ": keepalive\n\n"
                    elif pubsub_message["type"] == "message":
                        yield str(Message(**json.loads(pubsub_message["data"])))
            finally:
                pubsub.close()

        return app.response_class(generator(), mimetype="text/event-stream")


def create_app(config_filename: str = "config.toml") -> Flask:
    """Application factory."""
    app = Flask(
        __name__,
        static_folder="../frontend/dist/static",
        template_folder="../frontend/dist",
    )
    app.config["VITE_FOLDER_PATH"] = "frontend"
    vite = Vite()
    vite.init_app(app)
    # Load configuration.
    # First load the default config module, then any config file, then overload the environment.

    from slurp import config

    app.config.from_object("slurp.config.DefaultConfig")

    conf_file_load = app.config.from_file(
        os.path.join(os.getcwd(), config_filename),
        load=tomllib.load,
        text=False,
        silent=True,
    )
    if conf_file_load:
        app.logger.info("Configuration loaded from file successfully.")

    app.config.from_prefixed_env(prefix="SLURP")

    # Warn if the configuration has not been properly overloaded.
    if app.config["SECRET_KEY"] == config.DefaultConfig.SECRET_KEY:
        app.logger.warning(
            "SECRET_KEY has not been set - THIS IS NOT SECURE! Are you providing valid configuration?"
        )

    # Bind Celery
    __celery_init_app(app)

    # Bind Redis
    bind_redis(app)

    if isinstance(app.config["OUTPUTS"], str):
        app.logger.debug(f"Outputs pre-split: {app.config['OUTPUTS']}")
        # Normalise the OUTPUTS list to a list
        app.config["OUTPUTS"] = app.config.get("OUTPUTS", "").split(os.pathsep)
        app.logger.info(f"Configured outputs: {','.join(app.config['OUTPUTS'])}")

    fetcher_manager.init_app(app)

    app.logger.info(
        f"The following fetchers are enabled: [{', '.join([f.name for f in app.extensions['fetchers'].get_all()])}]"
    )

    app.jinja_env.filters["duration"] = format_duration

    app.register_blueprint(sse, url_prefix="/api/v1/stream")

    __register_sse_stream(app)

    app.register_blueprint(main_blueprint)

    app.register_blueprint(api_blueprint)

    return app


def serve():
    create_app().run(host="0.0.0.0", port=8000, debug=False)
