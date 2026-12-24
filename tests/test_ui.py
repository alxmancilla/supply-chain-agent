"""Render every Streamlit page against the in-process API (offline). Catches UI crashes the API tests miss."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from streamlit.testing.v1 import AppTest

from supply_chain_agent import services
from supply_chain_agent.api.app import create_app
from supply_chain_agent.ui import client as ui_client

APP = Path(__file__).resolve().parent.parent / "src" / "supply_chain_agent" / "ui" / "app.py"

# Streamlit only runs the page that st.navigation returns, so the harness returns the page function by name.
HARNESS = f"""
import sys, runpy
import streamlit as st
PAGE = "{{page}}"
class Picked:
    def __init__(self, fn): self.fn = fn
    def run(self): self.fn()
st.navigation = lambda pages, **_: Picked(sys._getframe(1).f_globals[PAGE])
runpy.run_path({str(APP)!r}, run_name="__main__")
"""

PAGES = ["overview_page", "resolution_page", "reorder_page", "returns_page", "approvals_page", "shipments_page",
         "memory_page"]


@pytest.fixture
def api(runtime, monkeypatch):
    http = TestClient(create_app())

    def call(self, method, path, **kwargs):
        response = http.request(method, path, **kwargs)
        if response.status_code >= 400:
            raise ui_client.APIError(response.status_code, response.text)
        return response.json()

    monkeypatch.setattr(ui_client.APIClient, "_call", call)
    # mongomock has no search-index commands; readiness is covered by the live `doctor`.
    monkeypatch.setattr(services, "readiness", lambda rt: [{"name": "search_indexes", "ok": True, "detail": "fake"}])
    return http


@pytest.mark.parametrize("page", PAGES)
def test_page_renders_without_errors(api, page):
    at = AppTest.from_string(HARNESS.replace("{page}", page), default_timeout=60).run()
    assert not at.exception, [str(e.value) for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    assert at.title
