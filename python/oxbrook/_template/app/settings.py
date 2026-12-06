"""Configuration, read from the environment when the app is built.

Each field is the variable of the same name in capitals after the prefix:
`debug` is `APP_DEBUG`. A missing or invalid value stops the app at startup
with every problem listed; `oxbrook settings app.main:app` shows them without
starting it.

`create_app()` in `app/main.py` creates the one instance and hands it to
handlers as `request.state.settings`. Do not create another at module level
and import it: a test could not replace it.
"""

from oxbrook import Settings


class AppSettings(Settings, prefix="APP_"):
    # Exception text in 500 responses. Development only.
    debug: bool = False

