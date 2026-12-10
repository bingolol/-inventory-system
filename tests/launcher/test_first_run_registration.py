"""桌面版首启注册链路的打包口径（#403）

用户能看到的唯一判据：装完双击图标，第一次打开出现「首次使用，请创建管理员账号」。
这条链路要三件东西同时成立，任何一件缺了界面就退回登录页或直接起不来：

1. 打包清单收进了空库模板（`inventory.spec` 的 datas）——缺了首启没有可复制的库；
2. 模板库是**空的且结构齐全**——拿开发库当模板会带进账号，首启直接判「已初始化」；
3. 首启拿模板建库后能通过上线版只读结构比对——空库过不了比对就拒绝启动。

测试只钉这三处的判定口径，不真跑 PyInstaller（构建在验收时单独实测）。
"""
import os
import sqlite3
import subprocess
import sys

import workspace


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SPEC_PATH = os.path.join(REPO_ROOT, "inventory.spec")
BUILD_PATH = os.path.join(REPO_ROOT, "build.py")
TEMPLATE_PATH = os.path.join(REPO_ROOT, "backend", "inventory.db.template")


def _spec_datas():
    """从 spec 里取出 datas 声明原文（spec 是 Python 脚本，直接 exec 太重）。"""
    with open(SPEC_PATH, encoding="utf-8") as f:
        return f.read()


def test_打包清单收进空库模板():
    """workspace.ensure_workspace 靠 _MEIPASS/inventory.db.template 首启建库，
    模板不进 datas 就等于首启没有库。"""
    spec = _spec_datas()
    assert "inventory.db.template" in spec, (
        "inventory.spec 的 datas 必须收进 backend/inventory.db.template，"
        "否则打包版首启复制不到空库，注册界面永远不会出现")
    assert "workspace.py" in spec or "BACKEND" in spec, "模板路径应由 BACKEND 常量派生"


def test_模板生成不复制开发库():
    """build.py 生成模板时若直接复制 backend/inventory.db，会把开发库里的
    admin/ai 账号一起发出去，用户首启即「已初始化」。"""
    with open(BUILD_PATH, encoding="utf-8") as f:
        source = f.read()
    assert "existing_db" not in source or "shutil.copy2(existing_db" not in source, (
        "build.py 不得把开发库 backend/inventory.db 复制成模板；"
        "模板必须由空工作区跑 init_db() 生成")


def test_模板库为空且结构齐全():
    """模板库必须 0 用户、0 账本，同时结构能过上线版只读比对。"""
    assert os.path.exists(TEMPLATE_PATH), (
        "模板库未生成：它是打包版首启建库的唯一来源，"
        "由 build.create_db_template() 生成并随仓库提交")
    con = sqlite3.connect(TEMPLATE_PATH)
    try:
        tables = {r[0] for r in con.execute(
            "select name from sqlite_master where type='table'")}
        assert "users" in tables, f"模板缺 users 表（只有 {len(tables)} 张表）"
        assert con.execute("select count(*) from users").fetchone()[0] == 0, (
            "模板库带了账号，用户首启会被判成「已初始化」，注册入口关闭")
        assert con.execute("select count(*) from accounts").fetchone()[0] == 0, (
            "模板库带了账本，首启会跳过建账")
    finally:
        con.close()


def test_空工作区模板库能过上线版结构比对():
    """打包版首启走 verify_schema_matches_models（只读比对，不补结构）。
    模板库过不了这条就会以「启动超时」收场，真因只在 startup_error.txt 里。"""
    assert os.path.exists(TEMPLATE_PATH), (
        "模板库未生成：它是打包版首启建库的唯一来源，"
        "由 build.create_db_template() 生成并随仓库提交")

    # 比对对象必须是模板库本身：把它复制进一个干净工作区再比对，
    # 不能拿 backend/ 当工作区（那里另有开发库，会比错文件）。
    import shutil
    import tempfile

    fresh = tempfile.mkdtemp(prefix="template-verify-")
    shutil.copy2(TEMPLATE_PATH, os.path.join(fresh, "inventory.db"))

    script = (
        "import sys;"
        "sys.path.insert(0, %r);"
        "import database;"
        "database._import_model_modules();"
        "database.verify_schema_matches_models(database._engine);"
        "print('VERIFY_OK')"
    ) % os.path.join(REPO_ROOT, "backend")

    env = dict(os.environ)
    env["INVENTORY_WORKSPACE"] = fresh
    env.pop("INVENTORY_TEST_MODE", None)
    env.pop("INVENTORY_TEST_RUN_ID", None)

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env=env, timeout=120, encoding="utf-8", errors="replace",
    )
    assert "VERIFY_OK" in (result.stdout or ""), (
        "模板库过不了上线版结构比对，打包版首启会拒绝启动：\n"
        + (result.stdout or "") + (result.stderr or ""))


def test_首启建库后可以注册首个管理员():
    """模板 → 空工作区 → bootstrap-status 必须允许建号。"""
    assert os.path.exists(TEMPLATE_PATH), (
        "模板库未生成：它是打包版首启建库的唯一来源，"
        "由 build.create_db_template() 生成并随仓库提交")

    import shutil
    import tempfile

    fresh = tempfile.mkdtemp(prefix="first-run-")
    db_path = os.path.join(fresh, "inventory.db")
    shutil.copy2(TEMPLATE_PATH, db_path)

    script = (
        "import sys, json;"
        "sys.path.insert(0, %r);"
        "from fastapi.testclient import TestClient;"
        "import main as app_main;"
        "iid = app_main.app.state.instance_identity['instance_id'];"
        "H = {'X-Instance-ID': iid};"
        "c = TestClient(app_main.app);"
        "c.__enter__();"
        "status = c.get('/api/auth/bootstrap-status', headers=H).json();"
        "reg = c.post('/api/auth/register', headers=H, json={"
        "  'username': 'boss', 'password': 'Passw0rd123',"
        "  'taxpayer_type': 'small_scale', 'urban_tax_rate_tier': 'city'});"
        "print('STATUS', json.dumps(status, ensure_ascii=False));"
        "print('REGISTER', reg.status_code, json.dumps(reg.json(), ensure_ascii=False)[:200]);"
        "c.__exit__(None, None, None);"
    ) % os.path.join(REPO_ROOT, "backend")

    env = dict(os.environ)
    env["INVENTORY_WORKSPACE"] = fresh
    env["SKIP_HARD_CONSTRAINTS"] = "1"
    env.pop("INVENTORY_TEST_MODE", None)
    env.pop("INVENTORY_TEST_RUN_ID", None)

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env=env, timeout=180, cwd=fresh, encoding="utf-8", errors="replace",
    )
    out = (result.stdout or "") + (result.stderr or "")
    assert '"can_bootstrap": true' in out, f"首启不允许建号：\n{out[-2000:]}"
    assert "REGISTER 200" in out, f"首启注册未成功：\n{out[-2000:]}"
