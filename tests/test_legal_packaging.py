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
        for required in ('servers/images.json', 'servers/models.lock.json', 'servers/tools', '.dockerignore',
                         'AI Prompts', 'main.py', 'run.sh', 'pyproject.toml'):
            assert required in args, required


def test_extracted_studio_source_imports_the_application_without_a_checkout():
    import subprocess
    import tarfile
    # Read the actual tracked source, not a fabricated tar header. The child
    # gets its own guarded state and imports only from the extracted archive.
    runner_spec = importlib.util.spec_from_file_location("source_fixture_gate", ROOT / "scripts/run_hardening_tests.py")
    runner = importlib.util.module_from_spec(runner_spec)
    runner_spec.loader.exec_module(runner)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        legal.source_archive('studio', tmp)
        source = tmp / 'source'; source.mkdir()
        with tarfile.open(tmp / 'SOURCE.tar.gz') as archive:
            names = archive.getnames()
            assert 'AI Prompts/prompt_to_read_narration' in names
            assert 'AI Prompts/prompt_to_add_vocal_events' in names
            assert not any(n.startswith(('local/', 'web/data/', '.git/')) for n in names)
            archive.extractall(source, filter='data')
        state = tmp / 'state'; state.mkdir()
        env = runner.isolated_env(state, sys.executable)
        code = ("import sys; from pathlib import Path; "
                f"sys.path[:0] = [{str(source / 'lib')!r}, {str(source / 'web')!r}]; "
                "import server, narrator_analysis, scene_chunking, script_enhancement; "
                f"assert Path(server.__file__).is_relative_to({str(source)!r}); "
                "assert server.app.title == 'AudioHearth backend'; "
                "assert narrator_analysis.READ_PROMPT and script_enhancement.PROMPT_TEMPLATE")
        result = subprocess.run([sys.executable, '-c', code], cwd=source, env=env,
                                capture_output=True, text=True, timeout=20)
        assert result.returncode == 0, result.stdout + result.stderr
        violations = Path(env['HARDENING_VIOLATIONS'])
        assert not violations.exists() or not violations.read_text(), 'startup accessed a real service'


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
