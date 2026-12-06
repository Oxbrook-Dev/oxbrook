from oxbrook.testing import TestClient

from app.main import create_app
from app.settings import AppSettings


def test_settings_come_from_the_environment():
    assert AppSettings().debug is False


def test_an_app_from_other_settings():
    # A test that needs other settings builds its own app from them, rather
    # than changing the environment or the app the other tests share.
    app = create_app(AppSettings(debug=True))
    assert app.debug is True
    with TestClient(app) as client:
        assert client.get("/livez").status_code == 200
