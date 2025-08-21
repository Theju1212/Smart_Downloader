import os
import io
import mimetypes
from urllib.parse import urlparse
import requests
from flask import Flask, render_template, request, jsonify, Response, stream_with_context, abort

app = Flask(__name__)

# ---- Config ----
MAX_DOWNLOAD_MB = float(os.getenv("MAX_DOWNLOAD_MB", "200"))  # Hard cap to protect your server
CHUNK_SIZE = 1024 * 64  # 64 KB
TIMEOUT = int(os.getenv("TIMEOUT", "20"))  # seconds

# A browser-like session to reduce hotlink blocks
session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36",
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9"
})

# ---- Helpers ----

PRIVATE_HOST_PREFIXES = (
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
)

PRIVATE_NET_PREFIXES = (
    "10.",
    "192.168.",
    "172.16.", "172.17.", "172.18.", "172.19.", "172.20.", "172.21.", "172.22.", "172.23.",
    "172.24.", "172.25.", "172.26.", "172.27.", "172.28.", "172.29.", "172.30.", "172.31.",
    "169.254.",  # link-local
)

def is_url_safe(user_url: str) -> bool:
    try:
        p = urlparse(user_url)
        if p.scheme not in ("http", "https"):
            return False
        host = (p.hostname or "").lower()
        if any(host.startswith(pref) for pref in PRIVATE_HOST_PREFIXES):
            return False
        if any(host.startswith(pref) for pref in PRIVATE_NET_PREFIXES):
            return False
        return True
    except Exception:
        return False

def categorize_size(mb: float | None):
    if mb is None:
        return "unknown"
    if mb < 5:
        return "low"
    if mb <= 50:
        return "medium"
    return "high"

def looks_like_youtube(u: str) -> bool:
    try:
        host = (urlparse(u).hostname or "").lower()
        return any(h in host for h in ("youtube.com", "youtu.be"))
    except Exception:
        return False

def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"

def head_or_get_headers(url: str):
    headers = {}
    status = None
    extra = {"Referer": origin_of(url)}
    try:
        r = session.head(url, allow_redirects=True, timeout=TIMEOUT, headers=extra)
        status = r.status_code
        headers = dict(r.headers)
        r.close()
    except Exception:
        pass
    try:
        r = session.get(url, allow_redirects=True, timeout=TIMEOUT, stream=True, headers=extra)
        for k, v in r.headers.items():
            headers.setdefault(k, v)
        status = status or r.status_code
        r.close()
    except Exception:
        pass
    return status, headers

def get_size_mb_from_headers(headers: dict) -> float | None:
    cl = headers.get("Content-Length") or headers.get("content-length")
    try:
        if cl is None:
            return None
        return int(cl) / (1024 * 1024)
    except Exception:
        return None

def filename_from_url(url: str) -> str:
    p = urlparse(url)
    name = os.path.basename(p.path) or "download"
    name = "".join(ch for ch in name if ch.isalnum() or ch in (".", "_", "-", " "))
    return name or "download"

def ensure_extension(name: str, content_type: str | None) -> str:
    # If no extension and we know content_type, guess one
    root, ext = os.path.splitext(name)
    if not ext and content_type:
        guessed = mimetypes.guess_extension(content_type.split(";")[0].strip())
        if guessed:
            return name + guessed
    return name

# ---- Routes ----

@app.get("/")
def index():
    return render_template("index.html")

@app.post("/analyze")
def analyze():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url or not is_url_safe(url):
        return jsonify({"ok": False, "error": "Please enter a valid http/https URL (not local/private)."}), 400

    if looks_like_youtube(url):
        return jsonify({
            "ok": True,
            "url": url,
            "downloadable": False,
            "reason": "YouTube links are stream-only per their Terms of Service; direct video downloads are not offered.",
            "advice": "You can still open the video in a new tab, or save its thumbnail/metadata."
        })

    status, headers = head_or_get_headers(url)
    size_mb = get_size_mb_from_headers(headers)
    category = categorize_size(size_mb)

    content_type = headers.get("Content-Type") or headers.get("content-type")
    if content_type:
        content_type = content_type.split(";")[0].strip()

    looks_like_webpage = (content_type == "text/html")

    return jsonify({
        "ok": True,
        "url": url,
        "status": status,
        "size_mb": size_mb,
        "size_category": category,
        "content_type": content_type,
        "downloadable": True,
        "looks_like_webpage": looks_like_webpage,
        "max_download_mb": MAX_DOWNLOAD_MB,
    })

@app.get("/download")
def download():
    url = (request.args.get("url") or "").strip()
    if not url or not is_url_safe(url):
        abort(400, description="Invalid URL.")

    if looks_like_youtube(url):
        abort(403, description="YouTube downloads are not supported.")

    # Peek headers
    status, headers = head_or_get_headers(url)
    size_mb = get_size_mb_from_headers(headers)
    if size_mb is not None and size_mb > MAX_DOWNLOAD_MB:
        abort(413, description=f"File is {size_mb:.2f} MB, above the {MAX_DOWNLOAD_MB:.0f} MB cap.")

    try:
        extra = {"Referer": origin_of(url)}
        upstream = session.get(url, stream=True, allow_redirects=True, timeout=TIMEOUT, headers=extra)
    except Exception as e:
        abort(502, description=f"Upstream fetch failed: {e}")

    if upstream.status_code not in (200, 206):
        abort(upstream.status_code, description=f"Upstream returned {upstream.status_code}. This link may require login or block hotlinking.")

    sent_bytes = 0
    ct = upstream.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip()
    name = filename_from_url(upstream.url or url)
    name = ensure_extension(name, ct)

    def generate():
        nonlocal sent_bytes
        try:
            for chunk in upstream.iter_content(chunk_size=CHUNK_SIZE):
                if chunk:
                    sent_bytes += len(chunk)
                    if (sent_bytes / (1024 * 1024)) > MAX_DOWNLOAD_MB:
                        upstream.close()
                        return
                    yield chunk
        finally:
            upstream.close()

    headers_out = {
        "Content-Type": ct,
        "Content-Disposition": f'attachment; filename="{name}"'
    }
    if upstream.headers.get("Content-Length"):
        headers_out["Content-Length"] = upstream.headers.get("Content-Length")

    return Response(stream_with_context(generate()), headers=headers_out)

if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=int(os.getenv("PORT", "5000")))