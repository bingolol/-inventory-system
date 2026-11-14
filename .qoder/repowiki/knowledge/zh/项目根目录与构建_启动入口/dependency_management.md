## 1. 使用的系统/工具

仓库是 Python + Vue/Electron 的多语言项目，采用两套独立的包管理器：

- **Python 后端**：使用 `pip` + `backend/requirements.txt` 声明运行时与开发依赖；测试隔离环境通过 `tests/requirements-isolation.txt` 引入主 requirements。
- **前端（Vue + Electron）**：使用 `npm`，依赖声明在 `frontend/package.json`，并通过 `frontend/package-lock.json`（lockfileVersion 3）锁定完整依赖树。
- **根级 npm 脚本**：`package.json`（仓库根）仅通过 `concurrently` 并行启动前后端，不承载业务依赖。

未发现 `pyproject.toml`、`Pipfile`、`poetry.lock`、`go.mod`、`vendor/` 等替代方案；也未配置私有 PyPI 源或 `GOPRIVATE` 等环境变量。所有第三方库均来自公共源（PyPI / npm registry）。