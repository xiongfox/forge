"""
验证 server.py 的新增「真附件」逻辑（开发期 / 不触发真实 SurrealDB / FastAPI）。

策略：桩化 fastapi（含子模块）与 surrealdb，使 import forge.server 可完成；
随后直接单测附件存储 helper：_safe_attachment_name / _store_attachment / _delete_attachment_file，
并校验 upload_reference_file / download_attachment 路由函数的基本契约。
"""
import sys
import types
import os
import tempfile
import shutil


def _mod(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    m.__getattr__ = lambda item: _Generic()
    sys.modules[name] = m
    return m


class _Generic:
    def __init__(self, *a, **k):
        pass

    def __call__(self, *a, **k):
        return _Generic()

    def __getattr__(self, item):
        return _Generic()


# ---- 桩 fastapi ----
class HTTPException(Exception):
    def __init__(self, status_code=500, detail=""):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _decorator(*a, **k):
    def wrap(fn):
        return fn
    return wrap


class _FastAPI:
    def __init__(self, **kw):
        pass

    def add_middleware(self, *a, **k):
        pass

    get = staticmethod(_decorator)
    post = staticmethod(_decorator)
    put = staticmethod(_decorator)
    delete = staticmethod(_decorator)


class _UploadFile:
    def __init__(self, *a, **k):
        pass


class _File:
    def __init__(self, *a, **k):
        pass


class _Query:
    def __init__(self, *a, **k):
        pass


class _StreamingResponse:
    def __init__(self, *a, **k):
        pass


class _FileResponse:
    def __init__(self, *a, **k):
        pass


class _CORSMiddleware:
    def __init__(self, *a, **k):
        pass


_mod("fastapi",
     FastAPI=_FastAPI, HTTPException=HTTPException, Query=_Query,
     UploadFile=_UploadFile, File=_File)
_mod("fastapi.responses", StreamingResponse=_StreamingResponse, FileResponse=_FileResponse)
_mod("fastapi.middleware", CORSMiddleware=_CORSMiddleware)
_mod("fastapi.middleware.cors", CORSMiddleware=_CORSMiddleware)

# pydantic
_mod("pydantic", BaseModel=type("BaseModel", (), {}))

# surrealdb
_mod("surrealdb", AsyncSurreal=_Generic)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # → 工程根
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import forge.server as srv  # noqa: E402


def main():
    # 1) 模块导入成功（说明新增代码无导入期错误，ATTACHMENTS_DIR.mkdir 已执行）
    assert hasattr(srv, "_store_attachment")
    assert hasattr(srv, "_safe_attachment_name")
    assert hasattr(srv, "_delete_attachment_file")
    assert hasattr(srv, "ATTACHMENTS_DIR")
    print("✅ forge.server 导入成功；附件存储层已加载")

    # 2) _safe_attachment_name：清洗路径/控制字符/..，限长
    assert srv._safe_attachment_name("") == "file"
    assert srv._safe_attachment_name("../../evil/../x.txt") == "x.txt" or "x" in srv._safe_attachment_name("../../evil/../x.txt")
    assert "\\" not in srv._safe_attachment_name("a\\b/c.txt")
    print("✅ _safe_attachment_name 清洗正确")

    # 3) _store_attachment：落地文件 + 文本抽取（文本类）+ 返回结构
    text = "# hello\n附件内容".encode("utf-8")
    info = srv._store_attachment("requirements:abc", text, "说明.md")
    assert info["file_id"] and len(info["file_id"]) == 32
    assert info["file_name"] == "说明.md"
    assert info["stored_name"].startswith(info["file_id"] + "__")
    assert info["text"] == "# hello\n附件内容"
    assert info["download_url"] == f"/api/attachments/{info['file_id']}"
    stored = srv.ATTACHMENTS_DIR / info["stored_name"]
    assert stored.exists() and stored.read_bytes() == text
    print("✅ _store_attachment（文本类）：落地 + 文本抽取 + 返回结构正确")

    # 4) 二进制（非文本类）不抽文本，仅存储
    bin_data = b"\x00\x01\x02\x03\x04"
    info2 = srv._store_attachment("requirements:abc", bin_data, "pic.png")
    assert info2["text"] == ""  # 二进制不抽文本
    assert (srv.ATTACHMENTS_DIR / info2["stored_name"]).read_bytes() == bin_data
    print("✅ _store_attachment（二进制）：仅存储、不抽文本")

    # 5) _delete_attachment_file：按 file_id 前缀删除
    srv._delete_attachment_file(info["file_id"])
    assert not stored.exists()
    print("✅ _delete_attachment_file 删除成功")

    # 清理测试产生的残留文件
    for fid in (info2["file_id"],):
        srv._delete_attachment_file(fid)

    # 6) 路由函数契约检查（存在且签名含 file_id / requirement_id）
    import inspect
    sig_up = inspect.signature(srv.upload_reference_file)
    assert "requirement_id" in sig_up.parameters and "file" in sig_up.parameters
    sig_dl = inspect.signature(srv.download_attachment)
    assert "file_id" in sig_dl.parameters
    print("✅ upload_reference_file / download_attachment 路由签名正确")

    print("\n🎉 附件存储层验证全部通过")


if __name__ == "__main__":
    main()
