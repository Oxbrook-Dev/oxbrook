"""The application: settings, what lives as long as the server, and the routes."""

from contextlib import asynccontextmanager

from oxbrook import App, Health

from . import notes
from .settings import AppSettings


def create_app(settings: AppSettings | None = None) -> App:
    """The app, configured by `settings`, or from the environment if None.

    A test that needs other settings builds its own app from them:
    `create_app(AppSettings(debug=True))`. Settings are frozen and shared by
    every worker loop, so a handler reads them from `request.state.settings`
    rather than importing them, and an app built from other settings is the
    only way to run with other values.
    """
    settings = settings or AppSettings()

    @asynccontextmanager
    async def lifespan(_app: App):
        # Runs once per process. What it yields is `request.state` in every
        # handler. A connection pool or async client does not go here: it
        # belongs to one event loop, and the server runs several. Make those
        # in a `worker_lifespan`, which runs once per loop (see AGENTS.md).
        yield {"settings": settings, "notes": notes.NoteStore()}

    app = App(
        title="{{title}}",
        version="0.1.0",
        debug=settings.debug,
        lifespan=lifespan,
        health=Health(),
    )
    app.include(notes.router)
    return app


app = create_app()
