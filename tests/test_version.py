"""The portal's reported version comes from the image, not from a stray file.

A VERSION file at the repo root used to feed this, but it sat outside the
add-on's Docker build context and was never copied in, so the container always
reported 0.0.0. config.yaml is now the single source and reaches the app as
APP_VERSION, shown on the admin dashboard and by /health.
"""
import importlib
import os

import yaml

APP_DIR = os.path.join(os.path.dirname(__file__), os.pardir, "dooropener")


def _reload_app_version(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("APP_VERSION", raising=False)
    else:
        monkeypatch.setenv("APP_VERSION", value)
    import app

    return importlib.reload(app).APP_VERSION


def test_version_comes_from_the_environment(monkeypatch):
    assert _reload_app_version(monkeypatch, "2.5.6") == "2.5.6"


def test_the_standalone_container_reads_it_from_the_manifest(monkeypatch):
    # Compose passes no version. The same one for every release would leave old
    # scripts in browsers, which keep them for a year per version.
    with open(os.path.join(APP_DIR, "config.yaml"), encoding="utf-8") as f:
        released = yaml.safe_load(f)["version"]
    assert _reload_app_version(monkeypatch, None) == released


def test_the_standalone_image_carries_the_manifest_and_sets_no_version():
    with open(os.path.join(APP_DIR, os.pardir, "Dockerfile.dev"), encoding="utf-8") as f:
        dockerfile = f.read()
    assert "COPY dooropener/config.yaml ./" in dockerfile
    assert "APP_VERSION" not in dockerfile


def test_a_stray_version_file_does_not_win(monkeypatch, tmp_path):
    """The exact regression: a VERSION file must not be consulted at all."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "VERSION").write_text("9.9.9")

    assert _reload_app_version(monkeypatch, "2.5.6") == "2.5.6"
