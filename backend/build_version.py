"""版本信息的唯一来源（#403）

本文件由 scripts/write_build_version.py 在构建时整体重写，不要手工编辑。
主版本在 backend/version.py；构建号、提交号、日期都由构建脚本写入。
"""

BUILD_INFO = {
    "major": '0',
    "build": '2122',
    "commit": 'ee8fdb87',
    "commit_full": 'ee8fdb87e51ab4320763923e4250187784466c65',
    "date": '20261220',
    "built_at": '2026-12-20T00:53:44',
    "dirty": False,
}


def version_string() -> str:
    """面向用户的一行版本号，形如 v0.403.0+20261210.f9376d80。"""
    info = BUILD_INFO
    suffix = f"+{info['date']}.{info['commit']}"
    if info.get("dirty"):
        suffix += ".dirty"
    return f"v{info['major']}.{info['build']}.0{suffix}"


def version_payload() -> dict:
    """完整版本信息：界面悬停提示与 /api/health 共用这一份。"""
    return {
        "version": version_string(),
        "major": BUILD_INFO["major"],
        "build": BUILD_INFO["build"],
        "commit": BUILD_INFO["commit"],
        "commit_full": BUILD_INFO["commit_full"],
        "build_date": BUILD_INFO["date"],
        "built_at": BUILD_INFO["built_at"],
        "dirty": bool(BUILD_INFO.get("dirty")),
    }
