"""Real Windows DPAPI roundtrip using ONLY a dedicated pytest temporary control directory."""
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys

import pytest

from backend import mcp_credential_store as store


@pytest.mark.skipif(os.name != "nt", reason="Windows current-user DPAPI")
def test_current_user_encrypts_separate_process_and_revoke(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_credential_root", lambda: tmp_path)
    workspace, pairing = "1" * 64, "2" * 32
    secret = secrets.token_urlsafe(32)
    store.save_device_secret(workspace, pairing, secret)
    file = tmp_path / workspace / f"{pairing}.dpapi"
    contents = file.read_bytes()
    assert secret.encode() not in contents
    assert store.load_device_secret(workspace, pairing) == secret
    script = """
import hashlib, sys
from pathlib import Path
from backend import mcp_credential_store as s
s._credential_root=lambda:Path(sys.argv[1])
assert hashlib.sha256(s.load_device_secret(sys.argv[2],sys.argv[3]).encode()).hexdigest()==sys.argv[4]
"""
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path), workspace, pairing,
                             hashlib.sha256(secret.encode()).hexdigest()],
                            cwd=Path(__file__).resolve().parents[2], capture_output=True, timeout=20)
    assert result.returncode == 0
    assert secret.encode() not in result.stdout + result.stderr
    with pytest.raises(store.McpCredentialStoreError):
        store.save_device_secret(workspace, pairing, secrets.token_urlsafe(32))
    assert file.read_bytes() == contents
    other_path = tmp_path / workspace / ("3" * 32 + ".dpapi")
    shutil.copyfile(file, other_path)
    with pytest.raises(store.McpCredentialStoreError):
        store.load_device_secret(workspace, "3" * 32)
    other_workspace = tmp_path / ("4" * 64)
    other_workspace.mkdir()
    shutil.copyfile(file, other_workspace / file.name)
    with pytest.raises(store.McpCredentialStoreError):
        store.load_device_secret("4" * 64, pairing)
    store.delete_device_secret(workspace, pairing)
    assert not file.exists()
    with pytest.raises(store.McpCredentialStoreError):
        store.load_device_secret(workspace, pairing)
    assert other_path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows credential failure paths")
def test_invalid_or_corrupt_rejected_without_plaintext(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "_credential_root", lambda: tmp_path)
    workspace, pairing = "a" * 64, "b" * 32
    with pytest.raises(store.McpCredentialStoreError):
        store.save_device_secret(workspace, "../escape", secrets.token_urlsafe(32))
    with pytest.raises(store.McpCredentialStoreError):
        store.save_device_secret(workspace, pairing, "not a high entropy device secret")
    store.save_device_secret(workspace, pairing, secrets.token_urlsafe(32))
    file = tmp_path / workspace / f"{pairing}.dpapi"
    file.write_bytes(b"not valid DPAPI")
    with pytest.raises(store.McpCredentialStoreError):
        store.load_device_secret(workspace, pairing)


@pytest.mark.skipif(os.name == "nt", reason="Non-Windows behavior")
def test_non_windows_has_no_plaintext_fallback():
    with pytest.raises(store.McpCredentialStoreError):
        store.save_device_secret("a" * 64, "b" * 32, secrets.token_urlsafe(32))
