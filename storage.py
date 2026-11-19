"""檔案儲存與歷史歸檔。純 Python,不依賴 Streamlit,可單獨測試。

資料夾結構(在 app.py 旁邊的 data/ 之下):
    data/NHI/            目前使用中的健保檔(+ manifest.json,記錄各檔上傳日期與雜湊值)
    data/NHI歷史資料檔/   舊檔歸檔處,檔名為「NHI_上傳日期_原檔名」
    data/TFDA/、data/TFDA歷史資料檔/   食藥署檔,同樣做法

儲存新檔時:先把新檔寫到暫存區 → 把目前使用中的舊檔改名移到歷史資料夾 → 新檔移入。
任何一步失敗都會還原,不會留下「舊檔已不見、新檔又沒進來」的狀況。
"""
import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

DATA_DIR = Path(__file__).parent / "data"
FOLDERS = {"NHI": ("NHI", "NHI歷史資料檔"), "TFDA": ("TFDA", "TFDA歷史資料檔")}
MANIFEST = "manifest.json"
STAGE = ".incoming"


@dataclass
class SaveResult:
    archived: list = field(default_factory=list)   # [(舊檔名, 歸檔後的完整路徑)]
    saved: list = field(default_factory=list)      # 新存入的檔名


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _file_digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _dirs(kind, base):
    cur, hist = FOLDERS[kind]
    return Path(base) / cur, Path(base) / hist


def _safe_name(name):
    n = Path(name).name                      # 去掉任何路徑,避免寫到資料夾外
    if not n or n.startswith(".") or n == MANIFEST:
        raise ValueError(f"不允許的檔名:{name!r}")
    return n


def _load_manifest(cur):
    p = cur / MANIFEST
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return {"files": {}}


def _save_manifest(cur, manifest):
    tmp = cur / (MANIFEST + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, cur / MANIFEST)          # 一次換掉,不會留下寫到一半的檔案


def current_files(kind, base=DATA_DIR):
    cur, _ = _dirs(kind, base)
    if not cur.exists():
        return []
    return sorted(p for p in cur.iterdir() if p.is_file() and not p.name.startswith(".") and p.name != MANIFEST)


def _upload_date(path, manifest):
    """檔案的上傳日期:優先用 manifest 的紀錄;手動放進去的檔案沒有紀錄,改用檔案修改日期。"""
    rec = manifest["files"].get(path.name)
    if rec and rec.get("uploaded_at"):
        return rec["uploaded_at"]
    return datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()


def _unique(dest: Path) -> Path:
    if not dest.exists():
        return dest
    k = 2
    while True:
        cand = dest.with_name(f"{dest.stem}_{k}{dest.suffix}")
        if not cand.exists():
            return cand
        k += 1


def same_as_current(kind, digests, base=DATA_DIR):
    """新檔的內容是否與目前使用中的檔案完全相同。digests 是新檔的 sha256 清單。"""
    files = current_files(kind, base)
    if not files:
        return False
    cur, _ = _dirs(kind, base)
    manifest = _load_manifest(cur)
    changed = False
    cur_digests = []
    for p in files:
        rec = manifest["files"].setdefault(p.name, {})
        if "sha256" not in rec or rec.get("size") != p.stat().st_size:
            rec["sha256"], rec["size"] = _file_digest(p), p.stat().st_size   # 手動放入的檔案,補登一次
            changed = True
        cur_digests.append(rec["sha256"])
    if changed:
        _save_manifest(cur, manifest)
    return sorted(cur_digests) == sorted(digests)


def describe_current(kind, base=DATA_DIR):
    cur, _ = _dirs(kind, base)
    manifest = _load_manifest(cur)
    return [{"檔名": p.name, "大小(MB)": round(p.stat().st_size / 1024 / 1024, 1),
             "上傳日期": _upload_date(p, manifest)} for p in current_files(kind, base)]


def list_history(kind, base=DATA_DIR):
    _, hist = _dirs(kind, base)
    if not hist.exists():
        return []
    return [{"檔名": p.name, "大小(MB)": round(p.stat().st_size / 1024 / 1024, 1)}
            for p in sorted(hist.iterdir(), reverse=True) if p.is_file()]


def archive_and_save(kind, files: dict, today: str, base=DATA_DIR) -> SaveResult:
    """files 是 {檔名: bytes}。舊檔改名為「{kind}_{上傳日期}_{原檔名}」移到歷史資料夾,再存入新檔。"""
    date.fromisoformat(today)
    if not files:
        raise ValueError("沒有要儲存的檔案。")
    clean = {}
    for name, data in files.items():
        n = _safe_name(name)
        if n in clean:
            raise ValueError(f"檔名重複:{n}")
        clean[n] = data

    cur, hist = _dirs(kind, base)
    cur.mkdir(parents=True, exist_ok=True)
    hist.mkdir(parents=True, exist_ok=True)
    stage = cur / STAGE
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()

    moved, promoted = [], []
    try:
        # 1. 新檔先寫到暫存區,並確認大小正確
        for n, data in clean.items():
            (stage / n).write_bytes(data)
            if (stage / n).stat().st_size != len(data):
                raise OSError(f"{n} 寫入後大小不符")
        # 2. 舊檔改名,移到歷史資料夾
        manifest = _load_manifest(cur)
        for p in current_files(kind, base):
            dest = _unique(hist / f"{kind}_{_upload_date(p, manifest).replace('-', '')}_{p.name}")
            shutil.move(str(p), str(dest))
            moved.append((p, dest))
        # 3. 新檔移入使用中的資料夾,並更新 manifest
        for n in clean:
            shutil.move(str(stage / n), str(cur / n))
            promoted.append(cur / n)
        _save_manifest(cur, {"files": {n: {"uploaded_at": today, "size": len(d), "sha256": digest(d)}
                                       for n, d in clean.items()}})
    except Exception:
        for p in promoted:                    # 還原:移除已放進去的新檔,把舊檔搬回原位
            p.unlink(missing_ok=True)
        for old, dest in reversed(moved):
            shutil.move(str(dest), str(old))
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    return SaveResult(archived=[(old.name, dest) for old, dest in moved], saved=list(clean))
