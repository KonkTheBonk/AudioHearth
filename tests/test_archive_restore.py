"""Archive restores keep conversion paths contained and support a new name."""
import io
import json
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import archive  # noqa: E402
import projects  # noqa: E402


def _archive(root, relatives=(), files=None, links=(), declared="Book"):
    target = root / "book.tar"
    contents = {
        "Book/_archive.json": json.dumps({"folder": declared, "flac_from_wav": list(relatives)}).encode(),
        "Book/Book.absp": json.dumps({"name": "Book"}).encode(),
        **(files or {}),
    }
    with tarfile.open(target, "w") as tar:
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, destination, kind in links:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = kind, destination
            tar.addfile(info)
    return target


def _decode(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(src.read_bytes())


def test_manifest_traversal_is_refused_before_any_conversion():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        outside = root / "outside.wav"
        outside.write_bytes(b"original wav")
        outside.with_suffix(".flac").write_bytes(b"original flac")
        source = _archive(root, ["audio/valid.wav", "../../outside.wav"],
                          {"Book/audio/valid.flac": b"valid audio"})
        with patch.object(archive, "_to_wav") as decode:
            try:
                archive.restore(source, root / "restored")
            except ValueError as e:
                assert "escapes" in str(e)
            else:
                raise AssertionError("an escaping manifest path was accepted")
            decode.assert_not_called()
        assert outside.read_bytes() == b"original wav"
        assert outside.with_suffix(".flac").read_bytes() == b"original flac"
        assert not (root / "restored").exists()


def test_absolute_manifest_paths_are_refused():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, [str(root / "outside.wav")])
        try:
            archive.restore(source, root / "restored")
        except ValueError:
            pass
        else:
            raise AssertionError("an absolute manifest path was accepted")
        assert not (root / "restored").exists()


def test_extracted_symlinks_cannot_redirect_either_audio_path():
    for suffix in (".wav", ".flac"):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = _archive(root, ["audio.wav"],
                              links=[(f"Book/audio{suffix}", f"../outside{suffix}", tarfile.SYMTYPE)])
            with patch.object(archive, "_to_wav") as decode:
                try:
                    archive.restore(source, root / "restored", name="Copy")
                except ValueError as e:
                    assert "escapes" in str(e)
                else:
                    raise AssertionError(f"the escaping {suffix} symlink was accepted")
                decode.assert_not_called()
            assert not (root / "restored" / "Copy").exists()
            assert not list((root / "restored").glob(".restore-*"))


def test_restore_under_a_new_name_keeps_project_files_and_decodes_audio():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, ["voices/Alice/neutral.wav"], {
            "Book/voices/Alice/neutral.flac": b"audio",
            "Book/voices/Alice/neutral.reference.txt": b"Hello there.",
            "Book/Novel/characters.json": b'[{"name":"Alice"}]',
        })
        with patch.object(archive, "_to_wav", side_effect=_decode):
            result = archive.restore(source, root / "restored", name="Copy", workers=1)
        restored = root / "restored" / "Copy"
        assert result == {"project_dir": str(restored), "clips": 1, "missing": []}
        assert projects.is_project(restored)
        assert projects.load(restored)["name"] == "Book"
        assert (restored / "voices/Alice/neutral.wav").read_bytes() == b"audio"
        assert (restored / "voices/Alice/neutral.reference.txt").read_bytes() == b"Hello there."
        assert (restored / "Novel/characters.json").read_bytes() == b'[{"name":"Alice"}]'
        assert not list(restored.rglob("*.flac"))
        assert not (restored / archive.MANIFEST_NAME).exists()
        assert not (root / "restored" / "Book").exists()
        assert not list((root / "restored").glob(".restore-*"))


def test_renamed_restore_preserves_internal_hardlinks_and_symlinks():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, files={"Book/notes.txt": b"notes"}, links=[
            ("Book/hard.txt", "Book/notes.txt", tarfile.LNKTYPE),
            ("Book/soft.txt", "notes.txt", tarfile.SYMTYPE),
        ])
        restored = Path(archive.restore(source, root / "restored", name="Copy")["project_dir"])
        assert (restored / "hard.txt").read_bytes() == b"notes"
        assert (restored / "hard.txt").stat().st_ino == (restored / "notes.txt").stat().st_ino
        assert (restored / "soft.txt").is_symlink()
        assert (restored / "soft.txt").read_bytes() == b"notes"


def test_missing_audio_is_reported_under_the_requested_name():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, ["voices/missing.wav"])
        result = archive.restore(source, root / "restored", name="Copy")
        assert result["missing"] == [str(root / "restored/Copy/voices/missing.wav")]


def test_failed_decoding_leaves_no_published_or_staged_project():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, ["audio.wav"], {"Book/audio.flac": b"audio"})
        with patch.object(archive, "_to_wav", side_effect=RuntimeError("decoder failed")):
            try:
                archive.restore(source, root / "restored", name="Copy", workers=1)
            except RuntimeError:
                pass
            else:
                raise AssertionError("a failed decode was reported as success")
        assert not list((root / "restored").iterdir())


def test_renamed_restore_refuses_an_existing_destination():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root)
        destination = root / "restored/Copy"
        destination.mkdir(parents=True)
        keep = destination / "keep.txt"
        keep.write_bytes(b"keep")
        try:
            archive.restore(source, destination.parent, name="Copy")
        except FileExistsError:
            pass
        else:
            raise AssertionError("the existing project was overwritten")
        assert keep.read_bytes() == b"keep"


def test_a_mismatched_original_folder_does_not_report_success():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = _archive(root, declared="Wrong")
        try:
            archive.restore(source, root / "restored", name="Copy")
        except ValueError:
            pass
        else:
            raise AssertionError("a restore with no matching members reported success")
        assert not list((root / "restored").iterdir())


def test_the_archive_project_root_cannot_be_a_symlink():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        source = root / "book.tar"
        with tarfile.open(source, "w") as tar:
            link = tarfile.TarInfo("Book")
            link.type, link.linkname = tarfile.SYMTYPE, "."
            tar.addfile(link)
            data = json.dumps({"folder": "Book", "flac_from_wav": []}).encode()
            info = tarfile.TarInfo("Book/_archive.json")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        try:
            archive.restore(source, root / "restored", name="Copy")
        except ValueError as e:
            assert "real directory" in str(e)
        else:
            raise AssertionError("a symlink project root was published")
        assert not list((root / "restored").iterdir())


def test_archive_and_destination_names_cannot_escape_the_projects_root():
    for declared, name in (("../Book", "Copy"), ("Book", "../Copy"), ("Book", "/Copy")):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            source = _archive(root, declared=declared)
            try:
                archive.restore(source, root / "restored", name=name)
            except ValueError:
                pass
            else:
                raise AssertionError("an escaping project folder name was accepted")
            assert not (root / "restored").exists()


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
