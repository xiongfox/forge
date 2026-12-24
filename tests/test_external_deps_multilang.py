"""外部依赖判定跨语言：不是只认 Java 类名，Python / TS / Go / Rust 等都要覆盖。

两条边界都要守：
  - 外：各语言 stdlib、第三方包、仓库 import/require 过的内部框架符号 —— 本地无定义，
    不判臆造（记 external，不进覆盖率分母）；
  - 内：仓库里真实定义的类/函数（哪怕文件名不是类名，如 Python `pay_service.py` 里的
    `PayService`、TS 一个文件多个 export、Go 同包多文件）以及本地模块导入 —— 绝不能被
    外部依赖名单「吞掉」；本地类 + 假成员仍照常判假。
"""

from forge.facts.cites import verify_cites
from forge.facts.common import TIER_CITABLE
from forge.facts.verify import VERDICT_FABRICATED, verify_doc_references
from forge.ledger.evidence import (
    invalidate_bindings,
    is_external_symbol,
    repo_defined_names,
    verify_evidence,
)


def _fact(fid, path, line, symbol):
    return {"id": fid, "system": "cb", "path": path, "line": line,
            "symbol": symbol, "tier": TIER_CITABLE, "state": "verified",
            "snippet": "", "kind": "method"}


def _binds(root):
    return [{"id": "cb", "name": "多语言服务", "git_url": "git@example.com:x.git",
             "branch": "main", "local_path": str(root)}]


def _write(root, rel, body):
    fp = root / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(body, encoding="utf-8")


def test_python_imports_aliases_and_stdlib_are_external(tmp_path):
    root = tmp_path / "pyrepo"
    _write(root, "app/core/config.py", "class Settings:\n    pass\n")
    _write(root, "app/services/pay_service.py",
           "import os\n"
           "import numpy as np\n"
           "import pandas as pd\n"
           "from internal.auth import AuthClient\n"
           "from requests import Session\n"
           "from app.core.config import Settings\n"
           "class PayService:\n"
           "    def create(self):\n"
           "        return np.array([os.path.join('a', 'b')])\n")
    roots = [root]

    # 标准库 / 第三方包（不依赖仓库是否 import 过也能判）
    assert is_external_symbol("os.path.join", roots)
    assert is_external_symbol("json.dumps", roots)
    assert is_external_symbol("requests.post", roots)
    assert is_external_symbol("BaseModel", roots)          # pydantic
    # 仓库 import 证据：别名（np / pd）、导入的类（Session / AuthClient）
    assert is_external_symbol("np.array", roots)
    assert is_external_symbol("pd.DataFrame", roots)
    assert is_external_symbol("Session", roots)
    assert is_external_symbol("AuthClient.verify", roots)
    # 本地模块导入（from app.core.config）不算外部依赖
    assert not is_external_symbol("Settings.load", roots)
    # 纯属虚构的类名仍不是外部依赖
    assert not is_external_symbol("DeletePayload.create", roots)


def test_python_local_class_in_snake_case_file_is_not_fabricated(tmp_path):
    root = tmp_path / "pyrepo"
    _write(root, "app/base.py", "class BaseService:\n    pass\n")
    _write(root, "app/models.py",
           "class PayOrderModel(BaseModel):\n"
           "    def create(cls):\n"
           "        return cls()\n")
    binds = _binds(root)
    facts = [_fact("F-1", "app/base.py", 1, "BaseService")]
    invalidate_bindings(binds)

    # 类名不等于文件名（PayOrderModel 在 models.py）：按源码定义认到本地类，不判臆造
    ok = verify_doc_references("# 审查\n\n- 落单：PayOrderModel.create()\n", binds, facts)
    assert ok["counts"][VERDICT_FABRICATED] == 0, ok["fabricated"]
    assert "payordermodel" in repo_defined_names([root])

    # 但本地类 + 假成员仍照常判假（不能因为「定义扫描」把假方法也放掉）
    bad = verify_doc_references("# 审查\n\n- 落单：PayOrderModel.placeGhostOrder()\n",
                                binds, facts)
    assert bad["counts"][VERDICT_FABRICATED] == 1, bad
    assert "placeGhostOrder" in bad["fabricated"][0]["reason"]


def test_ts_imports_aliases_and_manifest_deps_are_external(tmp_path):
    root = tmp_path / "tsrepo"
    _write(root, "web/src/index.ts",
           "import React, { useState as useS } from 'react';\n"
           "import axios from 'axios';\n"
           "import { debounce } from 'lodash';\n"
           "import { readFileSync } from 'node:fs';\n"
           "import LocalUtil from './local';\n"
           "export interface OrderModel { id: string }\n")
    _write(root, "package.json", '{"dependencies": {"dayjs": "^1.11.0"}}')
    roots = [root]

    assert is_external_symbol("axios.get", roots)
    assert is_external_symbol("useState", roots)
    assert is_external_symbol("useS", roots)                 # import 别名
    assert is_external_symbol("debounce", roots)             # 小写命名导入
    assert is_external_symbol("readFileSync", roots)         # node:fs 命名导入
    assert is_external_symbol("fs.readFileSync", roots)
    assert is_external_symbol("React", roots)
    assert is_external_symbol("dayjs", roots)                # package.json 依赖
    assert not is_external_symbol("LocalUtil", roots)        # 相对导入：本地模块
    assert not is_external_symbol("GhostWidget.render", roots)
    # TS 本地 interface（定义在非同名文件里）也算本地定义
    assert "ordermodel" in repo_defined_names(roots)


def test_ts_local_interface_is_not_fabricated(tmp_path):
    root = tmp_path / "tsrepo"
    _write(root, "web/src/models.ts",
           "export interface OrderModel { id: string }\n"
           "export class PayClient {\n  send() {}\n}\n")
    binds = _binds(root)
    facts = [_fact("F-1", "web/src/models.ts", 1, "OrderModel")]
    invalidate_bindings(binds)

    res = verify_doc_references("# 审查\n\n- 入口：OrderModel.find()\n", binds, facts)
    assert res["counts"][VERDICT_FABRICATED] == 0, res["fabricated"]
    # 本地类 + 假方法：仍拦
    bad = verify_doc_references("# 审查\n\n- 入口：PayClient.chargeGhost()\n", binds, facts)
    assert bad["counts"][VERDICT_FABRICATED] == 1, bad


def test_go_and_rust_imports_and_local_modules(tmp_path):
    root = tmp_path / "gorepo"
    _write(root, "go.mod", "module git.local/shop\n\nrequire github.com/gin-gonic/gin v1.9.0\n")
    _write(root, "svc/main.go",
           'package svc\n'
           'import (\n'
           '  "fmt"\n'
           '  "net/http"\n'
           '  g "github.com/gin-gonic/gin"\n'
           '  "git.local/shop/internal/pay"\n'
           ')\n'
           'type OrderService struct{}\n'
           'func (s *OrderService) Create() {}\n')
    _write(root, "src/lib.rs",
           "use std::collections::HashMap;\n"
           "use serde::{Serialize, Deserialize};\n"
           "use crate::pay::PayClient;\n"
           "pub struct OrderRepo;\n")
    _write(root, "Cargo.toml", "[package]\nname = \"shop\"\n\n[dependencies]\n"
                               "tokio = \"1\"\nserde = \"1\"\n")
    roots = [root]

    assert is_external_symbol("fmt.Println", roots)
    assert is_external_symbol("http.Client", roots)
    assert is_external_symbol("g.Int", roots)                # Go import 别名
    assert not is_external_symbol("pay.Init", roots)         # 本模块内包：本地
    assert not is_external_symbol("git.local.shop.internal.pay.Init", roots)
    assert is_external_symbol("HashMap", roots)
    assert is_external_symbol("Serialize", roots)
    assert is_external_symbol("tokio.spawn", roots)          # Cargo.toml 依赖
    assert not is_external_symbol("PayClient", roots)        # crate:: 本地导入
    assert not is_external_symbol("GhostService.run", roots)

    # Go 同包多文件里定义的类型（OrderService 不在同名文件里）→ 本地定义
    defined = repo_defined_names(roots)
    assert "orderservice" in defined
    assert "orderrepo" in defined
    binds = _binds(root)
    facts = [_fact("F-1", "svc/main.go", 9, "OrderService")]
    invalidate_bindings(binds)
    res = verify_doc_references("# 审查\n\n- 订单服务：OrderService\n", binds, facts)
    assert res["counts"][VERDICT_FABRICATED] == 0, res["fabricated"]


def test_manifest_dependencies_are_external(tmp_path):
    root = tmp_path / "manifests"
    _write(root, "requirements.txt", "celery==5.3.0\npython-dateutil>=2.8\n-r other.txt\n")
    _write(root, "pyproject.toml",
           "[project]\nname = \"demo\"\ndependencies = [\"httpx>=0.27\", \"pydantic[extra]>=2\"]\n")
    _write(root, "Cargo.toml", "[package]\nname = \"demo\"\n\n[dependencies]\n"
                               "reqwest = { version = \"0.12\" }\n")
    roots = [root]

    assert is_external_symbol("celery.App", roots)
    assert is_external_symbol("dateutil.parser", roots)
    assert is_external_symbol("httpx.AsyncClient", roots)
    assert is_external_symbol("pydantic.BaseModel", roots)
    assert is_external_symbol("reqwest.Client", roots)
    assert not is_external_symbol("NotADep.color", roots)


def test_cache_invalidation_for_deps_and_defined(tmp_path):
    root = tmp_path / "pyrepo"
    _write(root, "app/service.py", "class PayService:\n    pass\n")
    binds = _binds(root)
    roots = [root]
    invalidate_bindings(binds)

    assert not is_external_symbol("InvoiceClient.send", roots)
    assert not is_external_symbol("RefundModel", roots)
    assert "refundmodel" not in repo_defined_names(roots)

    _write(root, "app/billing.py",
           "from internal.billing import InvoiceClient\n"
           "class RefundModel:\n"
           "    pass\n")
    # 缓存未失效：还是旧结论（_INDEX_CACHE/_IMPORT_CACHE 同生命周期）
    assert not is_external_symbol("InvoiceClient.send", roots)
    invalidate_bindings(binds)
    assert is_external_symbol("InvoiceClient.send", roots)
    assert not is_external_symbol("RefundModel", roots)      # 本地定义优先于外部名单
    assert "refundmodel" in repo_defined_names(roots)


def test_repo_usage_evidence_covers_wildcard_and_same_package_deps(tmp_path):
    """没有显式 import 也能证明是依赖：仓库源码里实际用过（通配符导入 / 同包 / new）。"""
    root = tmp_path / "javarepo"
    _write(root, "svc/AuditLogger.java",
           "package svc;\n"
           "import com.fw.log.*;\n"
           "public class AuditLogger {\n"
           "    void log() { GlobalMetrics.counter(\"x\"); new SmsGateway(); }\n"
           "}\n")
    roots = [root]

    assert is_external_symbol("GlobalMetrics.counter", roots)   # 通配符导入 + 源码用过
    assert is_external_symbol("SmsGateway", roots)              # new Xxx()（同包 / 隐式依赖）
    assert not is_external_symbol("FabricatedGateway.send", roots)


def test_ledger_evidence_accepts_python_defined_class(tmp_path):
    root = tmp_path / "pyrepo"
    _write(root, "app/models.py",
           "class PayOrderModel:\n"
           "    def create(self):\n"
           "        pass\n")
    binds = _binds(root)
    invalidate_bindings(binds)

    res = verify_evidence(["由 PayOrderModel 完成落单"], binds)
    assert res["checked"] is True
    assert res["missing"] == []
    assert res["found"] >= 1


def test_python_external_symbol_in_evidence_needs_no_path(tmp_path):
    root = tmp_path / "pyrepo"
    _write(root, "app/base.py", "class BaseService:\n    pass\n")
    _write(root, "app/pay.py", "from fastapi import APIRouter, Depends\n")
    binds = _binds(root)
    invalidate_bindings(binds)

    doc = ("# 审查\n\n"
           "证据：接入路由 APIRouter.include_router()；依赖注入 Depends(get_db)。\n")
    cites = verify_cites(doc, binds)
    assert cites["counts"].get("no_path", 0) == 0, cites["issues"]
