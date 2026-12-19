"""p.enc を作る・開く。中身は JSON。鍵は環境変数 XK(無ければ GEOPLOT_FULL_KEY)。

  python xbox.py pack   DIR      DIR の a.js・a.css・b.html から p.enc を作る(k は VIEWER_KEY / GEOPLOT_DATA_KEY)
  python xbox.py unpack DIR      p.enc を DIR に開く
  python xbox.py rekey           p.enc の k を今の VIEWER_KEY に入れ替える(viewer-key-sync.yml)

形: {"v":1,"salt":b64,"iv":b64,"ct":b64}。PBKDF2-SHA256(300000回)で作った鍵の AES-256-GCM。
"""
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import data_crypt

OUT = Path(__file__).resolve().parent / "p.enc"
ITER = 300000
FILES = {"js": "a.js", "css": "a.css", "sat": "b.html"}


def xkey():
    for name in ("XK", "GEOPLOT_FULL_KEY"):
        if os.environ.get(name, "").strip():
            return os.environ[name].strip()
    sys.exit("鍵がありません(環境変数 XK / GEOPLOT_FULL_KEY)")


def _aes(key, salt):
    return AESGCM(hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), salt, ITER, 32))


def seal(obj, key):
    salt, iv = os.urandom(16), os.urandom(12)
    ct = _aes(key, salt).encrypt(iv, json.dumps(obj, ensure_ascii=False).encode("utf-8"), None)
    b = lambda x: base64.b64encode(x).decode()
    return json.dumps({"v": 1, "salt": b(salt), "iv": b(iv), "ct": b(ct)}) + "\n"


def unseal(text, key):
    d = json.loads(text)
    u = base64.b64decode
    return json.loads(_aes(key, u(d["salt"])).decrypt(u(d["iv"]), u(d["ct"]), None))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "pack":
        src = Path(argv[2])
        obj = {k: (src / f).read_text(encoding="utf-8") for k, f in FILES.items()}
        obj["k"] = data_crypt.load_key()
        if (src / "s.txt").exists():   # 試験用: 衛星データの鍵を別に入れる(無ければ入力したパスワード)
            obj["s"] = (src / "s.txt").read_text(encoding="utf-8").strip()
        OUT.write_text(seal(obj, xkey()), encoding="utf-8")
    elif cmd == "unpack":
        dst = Path(argv[2])
        dst.mkdir(parents=True, exist_ok=True)
        obj = unseal(OUT.read_text(encoding="utf-8"), xkey())
        for k, f in FILES.items():
            (dst / f).write_text(obj[k], encoding="utf-8")
    elif cmd == "rekey":
        key = xkey()
        obj = unseal(OUT.read_text(encoding="utf-8"), key)
        new = data_crypt.load_key()
        if obj.get("k") == new:
            print("p.enc already up to date")
            return
        obj["k"] = new
        OUT.write_text(seal(obj, key), encoding="utf-8")
        print("p.enc updated")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
