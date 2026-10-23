"""cwbb_xqykjzz_export 单元测试 — 模板缺失时抛 BusinessError 而非原始 FileNotFoundError"""
import pytest

import crud.finance.cwbb_xqykjzz_export as mod
from errors import BusinessError


class TestTemplateMissing:
    def _export(self):
        return mod.export_cwbb_xqykjzz(
            db=None, account_id=1, report_type="monthly", date="2026-06-30", account=None,
        )

    def test_missing_template_raises_business_error(self, monkeypatch, tmp_path):
        monkeypatch.setattr(mod, "TEMPLATE_DIR", str(tmp_path / "no_such_dir"))
        monkeypatch.setattr(mod, "generate_cwbb_xqykjzz", lambda *a, **k: {})
        with pytest.raises(BusinessError) as exc_info:
            self._export()
        assert "模板" in exc_info.value.message
        assert "no_such_dir" in exc_info.value.message

    def test_error_lists_expected_filename(self, monkeypatch, tmp_path):
        """报错信息应包含期望的模板文件名，用户可照提示放置文件"""
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        monkeypatch.setattr(mod, "TEMPLATE_DIR", str(empty_dir))
        monkeypatch.setattr(mod, "generate_cwbb_xqykjzz", lambda *a, **k: {})
        with pytest.raises(BusinessError) as exc_info:
            self._export()
        assert ".xls" in exc_info.value.message

    @pytest.mark.parametrize("report_type", ["monthly", "quarterly", "annual"])
    def test_all_report_types_guarded(self, monkeypatch, tmp_path, report_type):
        monkeypatch.setattr(mod, "TEMPLATE_DIR", str(tmp_path / "gone"))
        monkeypatch.setattr(mod, "generate_cwbb_xqykjzz", lambda *a, **k: {})
        with pytest.raises(BusinessError):
            mod.export_cwbb_xqykjzz(
                db=None, account_id=1, report_type=report_type,
                date="2026-06-30", account=None,
            )
