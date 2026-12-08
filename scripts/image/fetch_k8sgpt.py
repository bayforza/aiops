"""Download the k8sgpt binary for the image (Dockerfile stage "k8sgpt"), checked against the release checksums.

    python fetch_k8sgpt.py <version> <amd64|arm64> <out-dir>     # an empty version does nothing
"""

import hashlib
import io
import sys
import tarfile
import urllib.request

version, arch, out = sys.argv[1], sys.argv[2] or "amd64", sys.argv[3]
if version:
    name = f"k8sgpt_Linux_{ {'amd64': 'x86_64', 'arm64': 'arm64'}[arch] }.tar.gz"
    base = f"https://github.com/k8sgpt-ai/k8sgpt/releases/download/{version}/"
    sums = {}
    for line in urllib.request.urlopen(base + "checksums.txt", timeout=60).read().decode().splitlines():
        if line.strip():
            digest, file = line.split()
            sums[file] = digest
    data = urllib.request.urlopen(base + name, timeout=300).read()
    if hashlib.sha256(data).hexdigest() != sums.get(name):
        sys.exit(f"k8sgpt {version}: checksum mismatch for {name}")
    with tarfile.open(fileobj=io.BytesIO(data)) as t:
        t.extract("k8sgpt", out, filter="data")
