"""客户提交数据的落盘管理。不用真数据库，"目录结构即数据库"：每个客户一个文件夹，
admin列表页现读现建，量级（几十到几百个客户）用不上真数据库。
"""

import json
import os
import re
import shutil
import tempfile
import zipfile
from datetime import date, datetime
from pathlib import Path

import excel_fill

_SAFE_ID_RE = re.compile(r"^S\d{8}-\d{3}$")
_SAFE_DOC_KEY_RE = re.compile(r"^[a-zA-Z0-9_]+$")


def _data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "../data")).resolve()


def _submissions_dir() -> Path:
    d = _data_dir() / "submissions"
    d.mkdir(parents=True, exist_ok=True)
    return d


def new_submission_id() -> str:
    today_prefix = f"S{date.today().strftime('%Y%m%d')}-"
    existing = [
        p.name for p in _submissions_dir().glob(f"{today_prefix}*") if p.is_dir()
    ]
    seq = len(existing) + 1
    return f"{today_prefix}{seq:03d}"


def _submission_dir(submission_id: str) -> Path | None:
    """路径穿越防护：submission_id必须匹配严格格式，且最终解析路径必须落在submissions目录下。"""
    if not _SAFE_ID_RE.match(submission_id):
        return None
    base = _submissions_dir()
    candidate = (base / submission_id).resolve()
    if base.resolve() not in candidate.parents and candidate != base.resolve():
        return None
    return candidate


def save_submission(
    submission_id: str,
    client_data: dict,
    uploaded_files: dict[str, Path],
    original_data: dict | None = None,
) -> Path:
    """把最终确认的数据落盘：搬运原始证件、写client_data.json、生成Excel。

    original_data: 如果提交时做过中文兜底翻译，这里传翻译前的原始数据，另存一份
    client_data_original.json 方便人工核对翻译是否准确（比如人名被翻译成了字面
    意思而不是罗马拼音）。没有翻译过就不用传。
    """
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        raise ValueError(f"非法的 submission_id: {submission_id}")

    uploads_dir = sub_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)

    for doc_key, src_path in uploaded_files.items():
        if src_path is None or not src_path.exists():
            continue
        if not _SAFE_DOC_KEY_RE.match(doc_key):
            continue
        dest = uploads_dir / f"{doc_key}{src_path.suffix}"
        shutil.copyfile(src_path, dest)

    client_data = dict(client_data)
    client_data["submission_id"] = submission_id
    client_data["submitted_at"] = datetime.now().isoformat(timespec="seconds")
    client_data["translated_from_original"] = original_data is not None

    (sub_dir / "client_data.json").write_text(
        json.dumps(client_data, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if original_data is not None:
        (sub_dir / "client_data_original.json").write_text(
            json.dumps(original_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    excel_path = sub_dir / f"AnnexI_{submission_id}.xlsx"
    excel_fill.fill_annex_i(client_data, excel_path)

    return sub_dir


def list_submissions() -> list[dict]:
    results = []
    for client_data_path in sorted(_submissions_dir().glob("*/client_data.json"), reverse=True):
        try:
            data = json.loads(client_data_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        results.append(
            {
                "submission_id": data.get("submission_id", client_data_path.parent.name),
                "submitted_at": data.get("submitted_at", ""),
                "company_name": (data.get("company") or {}).get("razao_social", ""),
                "ubo_name": (data.get("ubo") or {}).get("nome", ""),
                "administrador_name": (data.get("administrador") or {}).get("nome", ""),
                "translated_from_original": data.get("translated_from_original", False),
            }
        )
    return results


def get_submission(submission_id: str) -> dict | None:
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        return None
    client_data_path = sub_dir / "client_data.json"
    if not client_data_path.exists():
        return None
    return json.loads(client_data_path.read_text(encoding="utf-8"))


def get_excel_path(submission_id: str) -> Path | None:
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        return None
    path = sub_dir / f"AnnexI_{submission_id}.xlsx"
    return path if path.exists() else None


def get_upload_path(submission_id: str, doc_key: str) -> Path | None:
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None or not _SAFE_DOC_KEY_RE.match(doc_key):
        return None
    uploads_dir = sub_dir / "uploads"
    matches = list(uploads_dir.glob(f"{doc_key}.*"))
    return matches[0] if matches else None


def delete_submission(submission_id: str) -> bool:
    """删掉这个客户提交记录的整个文件夹（原始证件+client_data.json+生成的Excel）。"""
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None or not sub_dir.exists():
        return False
    shutil.rmtree(sub_dir)
    return True


_UNSAFE_FOLDER_CHARS_RE = re.compile(r"[/\\:*?\"<>|]")


def _sanitize_folder_name(name: str) -> str:
    name = _UNSAFE_FOLDER_CHARS_RE.sub("-", name).strip()
    return name or "unnamed"


# 海牙认证/POA固定需要的7份材料：CI/BR/NNC1(或NAR1)三份持股公司文件（AOA不需要），
# 加上代表人的地址证明/身份证正反面/护照四份个人证件。POA文件夹就是这7份再加Excel。
# 每一项是 (存储用的doc_key, 压缩包里显示的友好文件名)。
_HOLDING_DOC_KEYS = [
    ("holding_ci", "CI"),
    ("holding_br", "BR"),
    ("holding_nnc1", "NNC1"),
]
_PERSON_DOC_SUFFIXES = [
    ("proof_of_address", "Address Verification Document"),
    ("id_front", "Chinese National ID Card – Front Side"),
    ("id_back", "Chinese National ID Card – Back Side"),
    ("passport", "Passport"),
]


def _load_client_data(sub_dir: Path) -> dict:
    client_data_path = sub_dir / "client_data.json"
    if not client_data_path.exists():
        raise ValueError("找不到该客户的提交记录")
    return json.loads(client_data_path.read_text(encoding="utf-8"))


def _company_folder_name(sub_dir: Path, submission_id: str) -> str:
    client_data = _load_client_data(sub_dir)
    return _sanitize_folder_name(
        (client_data.get("company") or {}).get("razao_social") or submission_id
    )


def _collect_representative_files(sub_dir: Path) -> list[tuple[Path, str]]:
    """收集海牙认证/POA共用的7份文件：CI/BR/NNC1 + 代表人的地址证明+身份证正反面+护照。
    返回 (源文件路径, 压缩包里用的友好文件名) 列表。

    代表人证件优先用法人代表(administrador)的——注册/授权类文件按惯例用法人身份，
    不是最终受益人(UBO)；如果法人跟UBO是同一人（没有单独的admin_前缀文件），就退回
    用ubo_前缀的那一份，两边本来就是同一批文件。
    """
    uploads_dir = sub_dir / "uploads"
    files: list[tuple[Path, str]] = []
    if not uploads_dir.exists():
        return files

    for key, display_name in _HOLDING_DOC_KEYS:
        matches = list(uploads_dir.glob(f"{key}.*"))
        if matches:
            files.append((matches[0], f"{display_name}{matches[0].suffix}"))

    for suffix, display_name in _PERSON_DOC_SUFFIXES:
        found = None
        for prefix in ("admin", "ubo"):
            matches = list(uploads_dir.glob(f"{prefix}_{suffix}.*"))
            if matches:
                found = matches[0]
                break
        if found is not None:
            files.append((found, f"{display_name}{found.suffix}"))

    return files


def _build_export_zip(
    submission_id: str, folder_name: str, extra_files: list[tuple[Path, str]]
) -> tuple[Path, str]:
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        raise ValueError(f"非法的 submission_id: {submission_id}")

    files = _collect_representative_files(sub_dir) + extra_files

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"export_{submission_id}_"))
    zip_path = tmp_dir / f"{folder_name}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for src, display_name in files:
            zf.write(src, f"{folder_name}/{display_name}")

    return zip_path, f"{folder_name}.zip"


def build_hague_apostille_zip(submission_id: str) -> tuple[Path, str]:
    """海牙认证文件夹："{公司名}_海牙认证"，7份文件（CI/BR/NNC1+代表人的地址证明/
    身份证正反面/护照），不含Excel信息收集表。"""
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        raise ValueError(f"非法的 submission_id: {submission_id}")
    folder_name = f"{_company_folder_name(sub_dir, submission_id)}_海牙认证"
    return _build_export_zip(submission_id, folder_name, extra_files=[])


def build_poa_zip(submission_id: str) -> tuple[Path, str]:
    """POA文件夹：就用公司名命名（不带后缀），海牙认证那7份文件再加上生成的Excel
    信息收集表，一共8份。"""
    sub_dir = _submission_dir(submission_id)
    if sub_dir is None:
        raise ValueError(f"非法的 submission_id: {submission_id}")
    folder_name = _company_folder_name(sub_dir, submission_id)
    excel_path = sub_dir / f"AnnexI_{submission_id}.xlsx"
    extra = [(excel_path, "Brazilian Company Registration Information Form.xlsx")] if excel_path.exists() else []
    return _build_export_zip(submission_id, folder_name, extra_files=extra)
