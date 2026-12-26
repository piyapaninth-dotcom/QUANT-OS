"""The price chart page: served by the app, and it loads nothing from outside."""
import re

from fastapi.testclient import TestClient

from tradeplat.api.main import STATIC, create_app


def test_the_page_and_its_library_are_served_from_this_app():
    client = TestClient(create_app())
    page = client.get("/")
    assert page.status_code == 200 and "/api/v1/candles" in page.text
    loaded = re.findall(r'(?:src|href)="([^"]+)"', page.text)
    assert loaded == ["/static/lightweight-charts.standalone.production.js"]
    assert client.get(loaded[0]).status_code == 200
    assert "http://" not in page.text and "https://" not in page.text
    assert "innerHTML" not in page.text
    assert (STATIC / "lightweight-charts.LICENSE").exists()
