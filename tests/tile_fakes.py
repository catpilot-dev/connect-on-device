"""Fakes shared by the tile manager tests: cell archives, manifests, a fake network."""

import hashlib
import io
import json
import tarfile
import urllib.error
from contextlib import contextmanager
from unittest.mock import patch

import tile_manager

BASE_URL = "https://example.test/osm-hw-2026.12.01/"
MANIFEST_URL = "https://github.com/catpilot-dev/plugins/releases/download/osm-hw-latest/manifest.json"


class FakeResp:
  """Minimal urlopen() response serving `body` in chunks."""

  def __init__(self, body=b"", chunks=None, on_read=None):
    self._buf = io.BytesIO(body)
    self._chunks = chunks
    self._on_read = on_read
    self.reads = 0

  def read(self, n=-1):
    self.reads += 1
    if self._on_read:
      self._on_read(self)
    if self._chunks is not None:
      if self.reads > len(self._chunks):
        return b""
      return self._chunks[self.reads - 1]
    return self._buf.read(n)

  def info(self):
    return {}

  def geturl(self):
    return ""

  def close(self):
    pass

  def __enter__(self):
    return self

  def __exit__(self, *a):
    return False


def http_error(url, code):
  return urllib.error.HTTPError(url, code, "err", {}, None)


def tar_bytes(build):
  buf = io.BytesIO()
  with tarfile.open(fileobj=buf, mode="w:gz") as t:
    build(t)
  return buf.getvalue()


def add_file(t, name, data=b"x"):
  ti = tarfile.TarInfo(name)
  ti.size = len(data)
  t.addfile(ti, io.BytesIO(data))


def cell_tar(lat, lon, files):
  """A published-style cell archive: offline_hw/<lat>/<lon>/<tile>."""
  def build(t):
    for name, data in files.items():
      add_file(t, f"offline_hw/{lat}/{lon}/{name}", data)
  return tar_bytes(build)


def manifest_dict(cells, build="2026.12.01", base_url=BASE_URL):
  """cells: {(lat, lon): archive bytes} -> manifest dict (sha256 of the archive)."""
  return {
    "schema": 1,
    "build": build,
    "osm_replication": "2026-12-01T21:21:00Z",
    "generator_commit": "abc1234",
    "base_url": base_url,
    "cells": [
      {"lat": lat, "lon": lon, "file": f"{lat}_{lon}.tar.gz",
       "sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body), "tiles": 1}
      for (lat, lon), body in sorted(cells.items())
    ],
  }


class FakeNet:
  """Stands in for urllib.request.urlopen.

  routes: url -> bytes | Exception | list (consumed one per request, the last
  entry repeats) | callable(url) -> response. Unknown URLs answer 404.
  """

  def __init__(self):
    self.routes = {}
    self.calls = []
    self.kwargs = []

  def serve_manifest(self, manifest):
    self.routes[MANIFEST_URL] = json.dumps(manifest).encode()

  def serve_cells(self, cells, base_url=BASE_URL):
    for (lat, lon), body in cells.items():
      self.routes[f"{base_url}{lat}_{lon}.tar.gz"] = body

  def count(self, url):
    return sum(1 for c in self.calls if c == url)

  def __call__(self, url, *args, **kwargs):
    url = getattr(url, "full_url", url)
    self.calls.append(url)
    self.kwargs.append((args, kwargs))
    route = self.routes.get(url)
    if isinstance(route, list):
      route = route.pop(0) if len(route) > 1 else route[0]
    if route is None:
      raise http_error(url, 404)
    if isinstance(route, BaseException):
      raise route
    if callable(route):
      return route(url)
    return FakeResp(route)


@contextmanager
def patched_osm(base):
  """Point tile_manager at `base`, with a fresh manifest cache and no retry delay."""
  with patch.object(tile_manager, "OSM_BASE", base), \
       patch.object(tile_manager, "OSM_HW", base / "offline_hw"), \
       patch.object(tile_manager, "OSM_TMP", base / "tmp"), \
       patch.object(tile_manager, "RETRY_DELAY", 0):
    tile_manager._manifest_cache = None
    try:
      yield base
    finally:
      tile_manager._manifest_cache = None


def write_cell(base, lat, lon, files):
  d = base / "offline_hw" / str(lat) / str(lon)
  d.mkdir(parents=True, exist_ok=True)
  for name, data in files.items():
    (d / name).write_bytes(data)
  return d
