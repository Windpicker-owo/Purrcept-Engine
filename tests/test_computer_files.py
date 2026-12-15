"""在临时目录验证文本页、版本发布和有界检索，不触碰真实桌面。"""

import codecs
import hashlib
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from purrcept_engine.plugins.computer.files import (
    EditFile,
    Encoding,
    FileParameters,
    ListDir,
    ReadFile,
    SearchFiles,
    WriteFile,
    run_file_operation,
)
from purrcept_engine.plugins.computer.models import ComputerError
from purrcept_engine.values import JsonObject


def run(base: Path, parameters: FileParameters) -> JsonObject:
    return run_file_operation(base, parameters, lambda: None)


@pytest.mark.parametrize(
    ("encoding", "bom"),
    [
        ("utf-8", b""),
        ("utf-8", codecs.BOM_UTF8),
        ("utf-16-le", codecs.BOM_UTF16_LE),
        ("utf-16-be", codecs.BOM_UTF16_BE),
        ("gb18030", b""),
    ],
)
def test_edit_preserves_encoding_and_line_endings(
    tmp_path: Path, encoding: Encoding, bom: bytes
) -> None:
    path = tmp_path / "中文.txt"
    data = bom + "原文\r\n第二行\r\n".encode(encoding)
    path.write_bytes(data)
    selected: Encoding = "gb18030" if encoding == "gb18030" else "utf-8"
    page = run(tmp_path, ReadFile(path=path.name, limit=1, encoding=selected))
    version = hashlib.sha256(data).hexdigest()
    assert page["content"] == "原文\r\n" and page["version"] == version
    assert page["next_offset"] == 1 and page["truncated"]
    tail = run(tmp_path, ReadFile(path=str(path), offset=1, encoding=selected))
    assert tail["content"] == "第二行\r\n" and not tail["truncated"]
    result = run(
        tmp_path,
        EditFile(
            path=path.name,
            encoding=selected,
            old_text="第二行",
            new_text="修改\n结束",
            expected_version=version,
        ),
    )
    expected = bom + "原文\r\n修改\r\n结束\r\n".encode(encoding)
    assert path.read_bytes() == expected
    assert result["replacements"] == 1 and result["version"] == hashlib.sha256(expected).hexdigest()


def test_long_line_continuation_and_strict_parameters(tmp_path: Path) -> None:
    content = "长" * 150_000 + "\nend"
    run(tmp_path, WriteFile(path="long", content=content))
    first = run(tmp_path, ReadFile(path="long"))
    assert first["next_offset"] == 0 and first["next_column"] == 131072
    second = run(tmp_path, ReadFile(path="long", column=131072))
    assert str(first["content"]) + str(second["content"]) == content
    assert not second["truncated"]
    with pytest.raises(ValidationError):
        EditFile.model_validate({"path": "long", "old_text": "x", "new_text": ""})
    with pytest.raises(ValidationError):
        ReadFile.model_validate({"path": "long", "limit": "5"})


def test_create_overwrite_and_ambiguous_edit(tmp_path: Path) -> None:
    path = tmp_path / "a"
    create = WriteFile(path="a", content="aaa")
    version = run(tmp_path, create)["version"]
    assert isinstance(version, str)
    with pytest.raises(ComputerError, match="已存在"):
        run(tmp_path, create)
    edit = EditFile(path="a", old_text="aa", new_text="b", expected_version=version)
    with pytest.raises(ComputerError, match="多个匹配"):
        run(tmp_path, edit)
    with pytest.raises(ComputerError, match="未匹配"):
        run(tmp_path, edit.model_copy(update={"old_text": "d"}))
    assert path.read_bytes() == b"aaa"
    result = run(tmp_path, edit.model_copy(update={"old_text": "a", "replace_all": True}))
    assert result["replacements"] == 3 and path.read_bytes() == b"bbb"
    overwrite = WriteFile(path="a", content="done", expected_version=version)
    for operation in (edit, overwrite):
        with pytest.raises(ComputerError, match="版本冲突"):
            run(tmp_path, operation)
    run(tmp_path, overwrite.model_copy(update={"expected_version": result["version"]}))
    assert path.read_bytes() == b"done"


def test_conflict_during_staging_does_not_replace_external_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "a"
    path.write_bytes(b"before")
    version = hashlib.sha256(b"before").hexdigest()

    def external_write(fd: int) -> None:
        del fd
        path.write_bytes(b"external")

    monkeypatch.setattr(os, "fsync", external_write)
    with pytest.raises(ComputerError, match="暂存期间"):
        run(tmp_path, WriteFile(path="a", content="ours", expected_version=version))
    assert path.read_bytes() == b"external" and list(tmp_path.iterdir()) == [path]


def test_directory_and_search_paging(tmp_path: Path) -> None:
    sub = tmp_path / "nested"
    sub.mkdir()
    (sub / "test.TXT").write_bytes(b"prefix\nA.B\naab\na.b")
    (tmp_path / "binary.txt").write_bytes(b"\x00")
    (tmp_path / "other.log").write_bytes(b"a.b")
    listing = run(tmp_path, ListDir(limit=1))
    assert listing["next_offset"] == 1 and listing["count"] == 1
    assert run(tmp_path, ListDir(offset=1))["count"] == 2
    search = SearchFiles(pattern="*.txt", query="a.b", limit=1)
    first = run(tmp_path, search)
    assert first["truncated"] and first["next_offset"] == 1 and first["skipped"] == 1
    hits = first["matches"]
    assert isinstance(hits, list) and isinstance(hits[0], dict)
    assert hits[0]["line"] == 2 and hits[0]["snippet"] == "A.B"
    second = run(tmp_path, search.model_copy(update={"offset": 1}))
    assert not second["truncated"] and second["count"] == 1
    assert run(tmp_path, SearchFiles(pattern="*.txt", recursive=False))["count"] == 1
    assert run(tmp_path, SearchFiles(pattern="*.txt", case_sensitive=True))["count"] == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX 文件名和执行权限")
def test_posix_atomic_edit_preserves_mode_and_case(tmp_path: Path) -> None:
    """冒号是 Linux 文件名的一部分，重写可执行文件须保留原有执行位。"""
    path = tmp_path / "Run:me"
    path.write_text("old", encoding="utf8")
    path.chmod(0o750)
    other = tmp_path / "run:me"
    other.write_text("other", encoding="utf8")
    run(
        tmp_path,
        WriteFile(
            path=path.name, content="new", expected_version=hashlib.sha256(b"old").hexdigest()
        ),
    )
    assert path.read_bytes() == b"new" and path.stat().st_mode & 0o777 == 0o750
    assert other.read_bytes() == b"other"
