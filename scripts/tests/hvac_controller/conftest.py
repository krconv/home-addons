import urllib.request

import pytest

_urlopen = urllib.request.urlopen


@pytest.fixture(autouse=True)
def no_egress(monkeypatch):
    """Tests reach only loopback servers; a forecast fetch that escaped its fake fails loudly."""
    def local_only(req, *a, **kw):
        u = req.full_url if isinstance(req, urllib.request.Request) else req
        if not u.startswith(("http://127.0.0.1", "http://localhost")):
            raise AssertionError(f"test tried to reach {u}")
        return _urlopen(req, *a, **kw)
    monkeypatch.setattr(urllib.request, "urlopen", local_only)
