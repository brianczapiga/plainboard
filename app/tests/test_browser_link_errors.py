import pytest


NAVIGATION = {"Accept": "text/html", "Sec-Fetch-Mode": "navigate"}


@pytest.mark.parametrize("path", [
    "/api/attachments/1",
    "/api/projects/1/work-report",
    "/api/projects/1/work-log",
])
def test_browser_download_links_send_signed_out_users_to_sign_in(client, path):
    client.cookies.clear()
    browser = client.get(path, headers=NAVIGATION, follow_redirects=False)
    assert browser.status_code == 303
    assert browser.headers["Location"] == "/"
    assert browser.headers["Cache-Control"] == "no-store"
    assert client.get(path).status_code == 401


@pytest.mark.parametrize(("path", "error"), [
    ("/api/attachments/9999", "not_found"),
    ("/api/auth/oidc/start", "not_found"),
    ("/api/auth/oidc/callback", "not_found"),
])
def test_broken_browser_links_open_the_plainboard_error_page(client, path, error):
    browser = client.get(path, headers=NAVIGATION, follow_redirects=False)
    assert browser.status_code == 303
    assert browser.headers["Location"] == f"/?browser_error={error}"
    api = client.get(path, headers={"Accept": "text/html", "Sec-Fetch-Mode": "cors"})
    assert api.status_code == 404
    assert api.headers["Content-Type"].startswith("application/json")
