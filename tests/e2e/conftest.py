"""Снимки для записки записываются только при явном запуске."""

import os
from pathlib import Path

import pytest


@pytest.fixture
def report_screenshot():
    directory = os.environ.get("DEMO_SCREENSHOTS")

    def capture(page, name):
        if directory:
            target = Path(directory) / f"{name}.png"
            target.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=target, full_page=True, animations="disabled")

    return capture
