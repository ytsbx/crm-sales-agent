from io import BytesIO

import pytest
from fastapi import UploadFile

from app.core.errors import AppError
from app.modules.file import storage


@pytest.mark.anyio
@pytest.mark.parametrize("shared,filename", [(True, "a.pdf"), (True, "a.mp4"), (False, "a.mp4")])
async def test_no_fallback(tmp_path, monkeypatch, shared, filename):
    base = tmp_path.resolve()
    monkeypatch.setattr(storage.settings, "file_root", str(base / "local"))
    key = "shared_file_root" if shared else "video_file_root"
    for value in ("", str(base / "missing"), str(base)):
        monkeypatch.setattr(storage.settings, key, value)
        with pytest.raises(AppError, match="NAS"):
            await storage.save_upload(UploadFile(BytesIO(b"test"), filename=filename), shared=shared)
    assert not list(base.iterdir())


@pytest.mark.anyio
async def test_distinct_roots_and_old_keys(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    monkeypatch.setattr(storage.settings, "file_root", str(base / "local"))
    monkeypatch.setattr(storage, "_on_network_disk", lambda fd: True)
    for name, prefix, shared in [("shared_file_root", "shared-nas/", True),
                                 ("video_file_root", "nas/", False)]:
        folder = base / name
        folder.mkdir()
        monkeypatch.setattr(storage.settings, name, str(folder))
        monkeypatch.setattr(storage, "_pinned_root", lambda fd: folder)
        key, _, _ = await storage.save_upload(UploadFile(BytesIO(b"demo"), filename="a.mp4"), shared=shared)
        assert key.startswith(prefix)
        assert storage.provider_of(key) == "nas"
        assert storage.absolute_path(key).read_bytes() == b"demo"
        assert storage.absolute_path(key).is_relative_to(folder)
    assert storage.absolute_path("2025/a.mp4") == base / "local/2025/a.mp4"
