"""
Finding models on 3D-printing sites.

Three kinds of source, depending on what each site allows:
  open      searchable without an account (Smithsonian, Sketchfab search)
  key       searchable once you add your own API key (Thingiverse, MyMiniFactory, Cults3D)
  link      no public API; ChitUI opens the site's own search page in a new tab
            (Printables, MakerWorld, Thangs, Nexprint, Creality Cloud)

Sites without an API are never scraped.
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, quote_plus, urljoin, urlparse

import requests

USER_AGENT = "ChitUI/2.0"
TIMEOUT = (5, 20)
MAX_DOWNLOAD = 300 * 1024**2
RESULTS = 24


class SourceError(RuntimeError):
    pass


@dataclass(frozen=True)
class Source:
    key: str
    name: str
    kind: str
    search_url: str                     # the site's own search page
    note: str = ""
    fields: tuple[str, ...] = ()        # names of the credentials it needs
    key_url: str = ""                   # where a user creates them
    can_import: bool = False
    hosts: tuple[str, ...] = ()         # only these hosts may be downloaded from


SOURCES = {s.key: s for s in (
    Source("smithsonian", "Smithsonian 3D", "open", "https://3d.si.edu/explore?edan_q={q}",
           "Museum scans, free to use (CC0)", can_import=True, hosts=("3d-api.si.edu",)),
    Source("sketchfab", "Sketchfab", "open", "https://sketchfab.com/search?q={q}&type=models&features=downloadable",
           "Downloadable models; check each licence", fields=("token",),
           key_url="https://sketchfab.com/settings/password", can_import=True,
           hosts=("sketchfab.com", "sketchfab-prod-media.s3.amazonaws.com")),
    Source("thingiverse", "Thingiverse", "key", "https://www.thingiverse.com/search?q={q}&type=things",
           fields=("token",), key_url="https://www.thingiverse.com/apps/create", can_import=True,
           hosts=("thingiverse.com",)),
    Source("myminifactory", "MyMiniFactory", "key", "https://www.myminifactory.com/search/?query={q}",
           "Miniatures and tabletop", fields=("key",),
           key_url="https://www.myminifactory.com/settings/developer"),
    Source("cults3d", "Cults3D", "key", "https://cults3d.com/en/search?q={q}",
           fields=("username", "key"), key_url="https://cults3d.com/en/api/keys"),
    Source("printables", "Printables", "link", "https://www.printables.com/search/models?q={q}"),
    Source("makerworld", "MakerWorld", "link", "https://makerworld.com/en/search/models?keyword={q}"),
    Source("thangs", "Thangs", "link", "https://thangs.com/search/{q}?scope=all"),
    Source("nexprint", "Nexprint", "link", "https://www.nexprint.com/en/search?q={q}",
           "Elegoo's own model site"),
    Source("crealitycloud", "Creality Cloud", "link", "https://www.crealitycloud.com/search?q={q}"),
)}


class KeyStore:
    """API keys in a private file. They are write-only from the browser's point of view."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def get(self, source: str) -> dict:
        return self._read().get(source, {})

    def set(self, source: str, values: dict | None) -> None:
        with self._lock:
            data = self._read()
            if values:
                data[source] = values
            else:
                data.pop(source, None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            partial = self.path.with_suffix(".part")
            partial.touch(mode=0o600)
            partial.write_text(json.dumps(data), "utf-8")
            os.replace(partial, self.path)


def describe(keys: KeyStore) -> list[dict]:
    out = []
    for s in SOURCES.values():
        connected = bool(keys.get(s.key))
        out.append({
            "key": s.key, "name": s.name, "kind": s.kind, "note": s.note,
            "fields": list(s.fields), "key_url": s.key_url, "connected": connected,
            "searchable": s.kind == "open" or (s.kind == "key" and connected),
            "can_import": s.can_import and (not s.fields or connected),
        })
    return out


def search_page(source: str, query: str) -> str:
    template = SOURCES[source].search_url
    encode = quote if "/{q}" in template else quote_plus
    return template.format(q=encode(query, safe=""))


# ── HTTP ────────────────────────────────────────────────────────────────────

def _json(source: Source, method: str, url: str, **kwargs):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json", **kwargs.pop("headers", {})}
    try:
        reply = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise SourceError(f"Could not reach {source.name}. Check the internet connection.") from exc
    if reply.status_code in (401, 403):
        raise SourceError(f"{source.name} refused the request. Check the API key.")
    if reply.status_code == 429:
        raise SourceError(f"{source.name} is limiting requests. Wait a minute and try again.")
    if not reply.ok:
        raise SourceError(f"{source.name} returned an error ({reply.status_code}).")
    try:
        return reply.json()
    except ValueError as exc:
        raise SourceError(f"{source.name} sent a reply ChitUI does not understand.") from exc


def _allowed(source: Source, url: str) -> bool:
    parts = urlparse(url)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and parts.port in (None, 443) and any(
        host == h or host.endswith("." + h) for h in source.hosts)


def download(source: Source, url: str, target: Path, headers: dict | None = None,
             progress: Callable[[float], None] = lambda f: None) -> None:
    """Download from the source's own hosts only, re-checking every redirect."""
    for _ in range(6):
        if not _allowed(source, url):
            raise SourceError(f"{source.name} pointed to an unexpected address, so the download was stopped.")
        try:
            reply = requests.get(url, headers={"User-Agent": USER_AGENT, **(headers or {})},
                                 timeout=TIMEOUT, stream=True, allow_redirects=False)
        except requests.RequestException as exc:
            raise SourceError(f"The download from {source.name} failed.") from exc
        with reply:
            if reply.is_redirect:
                url = urljoin(url, reply.headers["Location"])
                headers = None  # never forward a key to another address
                continue
            if not reply.ok:
                raise SourceError(f"{source.name} refused the download ({reply.status_code}).")
            total = int(reply.headers.get("Content-Length") or 0)
            if total > MAX_DOWNLOAD:
                raise SourceError(f"The file is too large ({total / 2**20:.0f} MB).")
            done = 0
            try:
                with open(target, "wb") as fh:
                    for chunk in reply.iter_content(1 << 18):
                        done += len(chunk)
                        if done > MAX_DOWNLOAD:
                            raise SourceError("The file is too large.")
                        fh.write(chunk)
                        progress(done / total if total else 0.5)
            except requests.RequestException as exc:
                raise SourceError(f"The download from {source.name} was interrupted.") from exc
            return
    raise SourceError(f"{source.name} redirected too many times.")


def _result(source: str, id, title, url, image=None, creator=None, licence=None, price=None) -> dict:
    return {"source": source, "id": str(id), "title": title or "Untitled", "url": url,
            "image": image, "creator": creator, "licence": licence, "price": price}


# ── Smithsonian ─────────────────────────────────────────────────────────────

_SI = "https://3d-api.si.edu"


def _si_files(query: dict) -> list[dict]:
    data = _json(SOURCES["smithsonian"], "GET", f"{_SI}/api/v1.0/content/file/search",
                 params={"file_type": "zip", "rows": 200, **query})
    return data.get("rows") or []


def search_smithsonian(query: str, keys: dict) -> list[dict]:
    found = {}
    for row in _si_files({"q": query}):
        content = row["content"]
        package = content["model_url"]
        if content.get("model_type") == "obj" and package not in found:
            found[package] = _result(
                "smithsonian", package, row["title"], f"{_SI}/voyager/{package}",
                image=f"{_SI}/content/document/{package}/scene-image-thumb.jpg",
                creator="Smithsonian Institution", licence="CC0")
    return list(found.values())[:RESULTS]


def fetch_smithsonian(id: str, folder: Path, keys: dict, progress) -> Path:
    files = [r["content"] for r in _si_files({"model_url": id})
             if r["content"].get("model_type") == "obj" and r["content"]["model_url"] == id]
    if not files:
        raise SourceError("The Smithsonian has no printable file for this object.")
    # The low-resolution scans still have ~100,000 triangles, plenty for resin.
    best = min(files, key=lambda f: (f.get("quality") != "Low_resolution", f.get("file_size") or 0))
    target = folder / "download.zip"
    download(SOURCES["smithsonian"], best["uri"], target, progress=progress)
    return target


# ── Sketchfab ───────────────────────────────────────────────────────────────

def search_sketchfab(query: str, keys: dict) -> list[dict]:
    data = _json(SOURCES["sketchfab"], "GET", "https://api.sketchfab.com/v3/search",
                 params={"type": "models", "q": query, "downloadable": "true", "count": RESULTS})
    out = []
    for m in data.get("results", []):
        images = sorted((m.get("thumbnails") or {}).get("images") or [], key=lambda i: i["width"])
        image = next((i["url"] for i in images if i["width"] >= 256), images[-1]["url"] if images else None)
        out.append(_result("sketchfab", m["uid"], m["name"], m["viewerUrl"], image,
                           (m.get("user") or {}).get("displayName"),
                           (m.get("license") or {}).get("label")))
    return out


def fetch_sketchfab(id: str, folder: Path, keys: dict, progress) -> Path:
    source = SOURCES["sketchfab"]
    links = _json(source, "GET", f"https://api.sketchfab.com/v3/models/{quote(id, safe='')}/download",
                  headers={"Authorization": f"Token {keys['token']}"})
    if "glb" not in links:
        raise SourceError("Sketchfab offers no GLB file for this model.")
    target = folder / "download.glb"
    download(source, links["glb"]["url"], target, progress=progress)
    return target


# ── Thingiverse ─────────────────────────────────────────────────────────────

def _thingiverse(path: str, keys: dict, **params):
    return _json(SOURCES["thingiverse"], "GET", f"https://api.thingiverse.com/{path}",
                 headers={"Authorization": f"Bearer {keys['token']}"}, params=params)


def search_thingiverse(query: str, keys: dict) -> list[dict]:
    data = _thingiverse(f"search/{quote(query, safe='')}", keys, type="things", per_page=RESULTS)
    hits = data.get("hits", []) if isinstance(data, dict) else data
    return [_result("thingiverse", t["id"], t.get("name"), t.get("public_url"),
                    t.get("preview_image") or t.get("thumbnail"),
                    (t.get("creator") or {}).get("name")) for t in hits]


def fetch_thingiverse(id: str, folder: Path, keys: dict, progress) -> Path:
    if not id.isdigit():
        raise SourceError("Unknown Thingiverse model.")
    files = [f for f in _thingiverse(f"things/{id}/files", keys)
             if Path(f["name"]).suffix.lower() in (".stl", ".obj", ".3mf")]
    if not files:
        raise SourceError("This Thing has no STL, OBJ or 3MF file.")
    best = max(files, key=lambda f: f.get("size") or 0)
    target = folder / ("download" + Path(best["name"]).suffix.lower())
    download(SOURCES["thingiverse"], best["download_url"], target,
             headers={"Authorization": f"Bearer {keys['token']}"}, progress=progress)
    return target


# ── Search only: these sites want downloads to happen on their own pages ────

def search_myminifactory(query: str, keys: dict) -> list[dict]:
    data = _json(SOURCES["myminifactory"], "GET", "https://www.myminifactory.com/api/v2/search",
                 params={"q": query, "per_page": RESULTS, "key": keys["key"]})
    out = []
    for m in data.get("items", []):
        images = m.get("images") or []
        cover = next((i for i in images if i.get("is_primary")), images[0] if images else {})
        image = (cover.get("thumbnail") or cover.get("original") or {}).get("url")
        out.append(_result("myminifactory", m["id"], m.get("name"), m.get("url"), image,
                           (m.get("designer") or {}).get("name")))
    return out


def search_cults3d(query: str, keys: dict) -> list[dict]:
    graphql = """query Search($q: String!, $limit: Int) {
      creationsSearchBatch(query: $q, limit: $limit) {
        results { identifier name url illustrationImageUrl creator { nick } price(currency: USD) { formatted } }
      }
    }"""
    data = _json(SOURCES["cults3d"], "POST", "https://cults3d.com/graphql",
                 json={"query": graphql, "variables": {"q": query, "limit": RESULTS}},
                 auth=(keys["username"], keys["key"]))
    if data.get("errors"):
        raise SourceError(f"Cults3D: {data['errors'][0].get('message', 'the search failed')}")
    results = ((data.get("data") or {}).get("creationsSearchBatch") or {}).get("results") or []
    return [_result("cults3d", c["identifier"], c["name"], c["url"], c.get("illustrationImageUrl"),
                    (c.get("creator") or {}).get("nick"),
                    price=(c.get("price") or {}).get("formatted")) for c in results]


_SEARCH = {"smithsonian": search_smithsonian, "sketchfab": search_sketchfab,
           "thingiverse": search_thingiverse, "myminifactory": search_myminifactory,
           "cults3d": search_cults3d}
_FETCH = {"smithsonian": fetch_smithsonian, "sketchfab": fetch_sketchfab,
          "thingiverse": fetch_thingiverse}


def search(source: str, query: str, keys: KeyStore) -> list[dict]:
    info = SOURCES[source]
    if info.kind == "key" and not keys.get(source):
        raise SourceError(f"Add your {info.name} API key first.")
    try:
        return _SEARCH[source](query, keys.get(source))
    except (KeyError, TypeError, AttributeError) as exc:
        raise SourceError(f"{info.name} changed its reply format, so results cannot be shown.") from exc


def fetch(source: str, id: str, folder: Path, keys: KeyStore, progress) -> Path:
    info = SOURCES[source]
    if source not in _FETCH:
        raise SourceError(f"Download this model on {info.name}, then drop the file here.")
    if info.fields and not keys.get(source):
        raise SourceError(f"Add your {info.name} API key to import directly.")
    return _FETCH[source](id, folder, keys.get(source), progress)
