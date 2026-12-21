#!/usr/bin/env python3
"""Проверяет папку для хостинга так же, как это сделает собачка:
подпись манифеста, наличие файлов, их размеры и sha256.

  python tools/verify_site.py --site site
  python tools/verify_site.py --url https://you.github.io/sobachka/manifest.txt   (проверить то, что уже на хостинге)
"""
import argparse
import base64
import hashlib
import sys
import urllib.request
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Sobachka-verify/1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--site")
    g.add_argument("--url")
    ap.add_argument("--pubkey", default=str(ROOT / "keys" / "public_key.pem"))
    args = ap.parse_args()

    if args.site:
        base = Path(args.site)
        read = lambda rel: (base / rel).read_bytes()  # noqa: E731
    else:
        prefix = args.url.rsplit("/", 1)[0] + "/"
        name = args.url.rsplit("/", 1)[1]
        read = lambda rel: fetch(prefix + rel if rel != "manifest.txt" else args.url)  # noqa: E731
        read_sig = lambda: fetch(args.url + ".sig")  # noqa: E731

    manifest = read("manifest.txt")
    sig_b64 = read("manifest.txt.sig") if args.site else read_sig()
    pub = serialization.load_pem_public_key(Path(args.pubkey).read_bytes())
    try:
        pub.verify(base64.b64decode(sig_b64.strip()), manifest, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        print("ПОДПИСЬ НЕ СХОДИТСЯ: собачка отклонит это обновление.")
        return 1
    print("Подпись в порядке.")

    ok = True
    text = manifest.decode("utf-8")
    settings = [line for line in text.splitlines()
                if line.split(" ", 1)[0] in {"volume", "sync-hours", "retry-hours", "announce", "moved"}]
    if settings:
        print("Настройки: " + "; ".join(settings))
    for line in text.splitlines():
        parts = line.split(" ", 4)
        if parts[0] == "sound":
            digest, size, name = parts[1], int(parts[2]), parts[3]
            rel = "sounds/" + name
        elif parts[0] == "firmware":
            digest, size, rel = parts[2], int(parts[3]), parts[4]
            name = rel
        else:
            continue
        try:
            data = read(rel)
        except Exception as e:  # noqa: BLE001
            print(f"  НЕТ ФАЙЛА {rel}: {e}")
            ok = False
            continue
        if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
            print(f"  НЕ СОВПАДАЕТ {rel}")
            ok = False
        else:
            print(f"  ок  {name}")
    print("Всё в порядке." if ok else "Есть ошибки.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
