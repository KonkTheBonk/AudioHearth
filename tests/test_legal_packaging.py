"""CPU-only legal bundle fixtures; no container engine, model or real state access."""
# hardening-gate: isolated
import importlib.util
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'servers/tools'))
import legal
import images

def test_each_artifact_has_only_its_selected_texts_and_verbatim_licences():
    with tempfile.TemporaryDirectory() as tmp:
        for kind in legal.TEXTS:
            dest = Path(tmp) / kind
            legal.bundle(kind, dest, 'fixture', with_source=False)
            for path in (dest / 'licenses').rglob('*'):
                if path.is_file():
                    assert path.read_bytes() == (ROOT / 'Legal/licenses' / path.relative_to(dest / 'licenses')).read_bytes()
            assert (dest / 'licenses/AGPL-3.0.txt').is_file()
            assert (dest / 'licenses/Inter-OFL.txt').exists() == (kind == 'studio')
            assert (dest / 'licenses/upstream/breeze-code/LICENSE').exists() == (kind == 'breeze')
            assert (dest / 'licenses/upstream/llama-cpp/LICENSE').exists() == (kind == 'llm')
            assert '(../LICENSING.md)' not in (dest / 'USER_FREEDOM.md').read_text()

def test_image_absolute_symlinks_never_read_host_files():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / 'root'; root.mkdir()
        target = root / 'etc'; target.mkdir(); (target / 'copyright').write_text('fixture text')
        docs = root / 'usr/share/doc/demo'; docs.mkdir(parents=True)
        (docs / 'copyright').symlink_to('/etc/copyright')
        (root / 'bad').symlink_to('/../../etc/copyright')
        assert legal.image_path(root, '/bad').read_text() == 'fixture text'
        data = legal.inventory(root)
        paths = {p['path'] for p in data['notice_files']}
        assert '/usr/share/doc/demo/copyright' in paths
        assert all(str(root) not in p for p in paths)

def test_source_bundle_includes_shared_build_metadata():
    import io
    import tarfile
    from unittest.mock import patch
    # Git is not invoked in the fixture. Record the requested paths and return
    # a valid archive; this guards against omitting the manifests needed by the builder.
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode='w') as tar:
        item = tarfile.TarInfo('LICENSE'); item.size = 7
        tar.addfile(item, io.BytesIO(b'fixture'))
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(legal.subprocess, 'check_output', return_value=raw.getvalue()) as git:
            legal.source_archive('studio', Path(tmp))
        args = git.call_args.args[0]
        for required in ('servers/images.json', 'servers/models.lock.json', 'servers/tools', '.dockerignore'):
            assert required in args, required


def test_manifest_builder_does_not_drop_llama_or_its_driver_requirement():
    assert {i['id'] for i in images.IMAGES} == {'studio', 'breeze-tts-cuda', 'breeze-tts-rocm', 'qwen3-tts-cuda', 'qwen3-tts-rocm', 'seed-vc-cuda', 'seed-vc-rocm', 'llm-cuda', 'llm-rocm'}
    for image in images.IMAGES:
        assert {'Legal', 'LICENSE', 'LICENSING.md', 'ATTRIBUTION.md', 'servers/tools/legal.py'} <= set(images.inputs(image))
    assert next(i for i in images.IMAGES if i['id'] == 'llm-cuda')['min_driver'] == 580

def test_studio_shared_changes_survive_context_exclusions():
    import subprocess
    from unittest.mock import patch
    # Real isolated Git history reproduces Git's global exclude-pathspec behavior.
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        def git(*args):
            return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
        git('init', '-q'); git('config', 'user.name', 'Fixture'); git('config', 'user.email', 'fixture@example.invalid')
        (root / 'servers/tools').mkdir(parents=True)
        (root / 'app.py').write_text('base')
        (root / 'servers/tools/legal.py').write_text('base')
        git('add', '.'); git('commit', '-qm', 'base')
        (root / 'servers/tools/legal.py').write_text('changed')
        git('add', '.'); git('commit', '-qm', 'shared change')
        expected = git('rev-parse', '--short', 'HEAD')
        studio = next(i for i in images.IMAGES if i['id'] == 'studio')
        with patch.object(images, 'REPO_ROOT', root):
            assert images.commit_of(studio) == expected
            (root / 'servers/tools/legal.py').write_text('uncommitted')
            try:
                images.commit_of(studio)
            except SystemExit as error:
                assert 'uncommitted changes' in str(error)
            else:
                raise AssertionError('shared dirty input was ignored')

if __name__ == '__main__':
    tests = [v for k,v in list(globals().items()) if k.startswith('test_') and callable(v)]
    for test in tests:
        test(); print('PASS', test.__name__)
    print(f'{len(tests)} legal packaging checks passed')
