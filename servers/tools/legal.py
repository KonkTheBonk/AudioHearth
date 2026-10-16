#!/usr/bin/env python3
"""Select offline legal files for an artifact; retain and index installed notices.

Called by images.py after the ordinary image build. The inventory reads an image
mount in a user namespace; it never imports or executes installed package code.
"""
from __future__ import annotations
import argparse
import email
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
TEXTS = {
    'studio': ['AGPL-3.0.txt', 'GPL-3.0.txt', 'EbookLib-AUTHORS.txt', 'Inter-OFL.txt', 'JetBrainsMono-OFL.txt'],
    'breeze': ['Apache-2.0.txt', 'upstream/breeze-code/LICENSE'],
    'qwen': ['Apache-2.0.txt', 'upstream/qwen3-tts/LICENSE', 'upstream/tts-audio-suite/LICENSE', 'upstream/encodec/LICENSE'],
    'seed-vc': ['GPL-3.0.txt', 'Apache-2.0.txt', 'upstream/seed-vc/LICENSE', 'upstream/encodec/LICENSE', 'upstream/bigvgan'],
    'llm': ['upstream/llama-cpp/LICENSE', 'upstream/llama-cpp/AUTHORS'],
    'desktop': [],
}
CREDITS = {
    'studio': 'EbookLib (Aleksandar Erkalov and contributors, AGPL); Parselmouth/Praat (GPL); lightnovel-crawler and its dependencies; Inter and JetBrains Mono (OFL). System, crawler and Python package notices remain installed and are indexed separately.',
    'breeze': 'BreezeBlue inference code, including credited Sesame and Hugging Face adaptations (Apache-2.0); CAMPPlus / 3D-Speaker contributors, copyright 2023 (Apache-2.0). The Breeze model has separate terms; its weights are not included here.',
    'qwen': 'Alibaba Qwen team and Hugging Face contributors (Apache-2.0); intermediary TTS Audio Suite code (see its included licence); Meta EnCodec and Phil Wang vector quantization notices retained in source. Historical intermediary provenance remains under review.',
    'seed-vc': 'Plachta and Seed-VC contributors (GPL-3.0); Meta EnCodec (MIT); NVIDIA BigVGAN and its credited included components; CAMPPlus / 3D-Speaker (Apache-2.0). Per-file notices remain authoritative. The rmvpe.py ROCm modification is marked in source.',
    'llm': 'Georgi Gerganov and llama.cpp/GGML contributors (MIT). The exact upstream licence and AUTHORS file are included. GPU and operating-system libraries retain separate terms.',
    'desktop': 'Electron and Chromium contributors. LICENSE.electron.txt and LICENSES.chromium.html are supplied beside the runtime; preserve both. AppImage runtime and other embedded components retain their own terms.',
}
NOTICE_NAME = re.compile(r'(?i)(^|[._-])(licen[cs]e[s]?|copying|copyright|notice[s]?|eula|authors|ofl)([._-]|$)')

def output(args, cwd=ROOT):
    return subprocess.check_output(args, cwd=cwd, text=True).strip()

def image_path(root, value):
    """Resolve image-absolute symlinks inside root, never against the host root."""
    parts = list(Path(str(value).lstrip('/')).parts)
    done = []
    links = 0
    while parts:
        part = parts.pop(0)
        if part in ('', '.'):
            continue
        if part == '..':
            if done:
                done.pop()
            continue
        candidate = root.joinpath(*done, part)
        if candidate.is_symlink():
            links += 1
            if links > 40:
                raise ValueError('Image symlink loop')
            target = os.readlink(candidate)
            if target.startswith('/'):
                done = []
            parts = list(Path(target.lstrip('/')).parts) + parts
        else:
            done.append(part)
    return root.joinpath(*done)

def inventory(root):
    notices, packages = [], []
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in files:
            path = Path(directory) / name
            relative = '/' + str(path.relative_to(root))
            if relative.startswith('/app/Legal/'):
                continue
            if NOTICE_NAME.search(name) or '/licenses/' in relative.lower():
                try:
                    resolved = image_path(root, relative)
                    if resolved.is_file() and resolved.stat().st_size < 10_000_000:
                        data = resolved.read_bytes()
                        notices.append({'path': relative, 'sha256': hashlib.sha256(data).hexdigest()})
                except (OSError, ValueError):
                    pass
            if (name == 'METADATA' and path.parent.name.endswith('.dist-info')) or (name == 'PKG-INFO' and path.parent.name.endswith('.egg-info')):
                msg = email.message_from_string(image_path(root, relative).read_text(errors='replace'))
                packages.append({'type': 'python-metadata', 'name': msg.get('Name'), 'version': msg.get('Version'), 'path': relative})
            elif relative.startswith('/opt/conda/conda-meta/') and name.endswith('.json'):
                msg = json.loads(image_path(root, relative).read_text())
                packages.append({'type': 'conda', 'name': msg.get('name'), 'version': msg.get('version'), 'build': msg.get('build'), 'license': msg.get('license')})
    status = image_path(root, '/var/lib/dpkg/status')
    if status.is_file():
        for block in status.read_text().split('\n\n'):
            msg = email.message_from_string(block)
            if msg.get('Status') == 'install ok installed':
                packages.append({'type': 'dpkg', 'name': msg.get('Package'), 'version': msg.get('Version'), 'source': msg.get('Source', msg.get('Package'))})
    return {'schema': 1, 'notice_files': sorted(notices, key=lambda x: x['path']),
            'packages': sorted(packages, key=lambda x: (x['type'], x['name'] or '', x.get('path', ''))),
            'scope': 'Installed metadata and notice-file index, not a complete binary SBOM or licence clearance. Python records may include cached copies.'}

def write_inventory(root, dest):
    data = inventory(root)
    (dest / 'INSTALLED_PACKAGES.json').write_text(json.dumps(data, indent=2) + '\n')
    lines = ['# Installed notices', '', 'These files remain at their installed paths in this image. This index does not replace their contents.',
             'Versions and package metadata are recorded in INSTALLED_PACKAGES.json.', '',
             'Discovery uses filenames and metadata; absence from this list does not mean a component has no licence.', '',
             '| Installed path | SHA-256 |', '|---|---|']
    lines += [f"| `{n['path']}` | `{n['sha256']}` |" for n in data['notice_files']]
    (dest / 'INSTALLED_NOTICES.md').write_text('\n'.join(lines) + '\n')

def source_archive(kind, dest, root=ROOT):
    common = ['LICENSE', 'LICENSING.md', 'ATTRIBUTION.md', 'Legal', '.dockerignore', '.gitignore',
              'servers/tools', 'servers/images.json', 'servers/models.lock.json', 'servers/NOTICE.md']
    paths = {'studio': ['lib', 'web', 'AI Prompts', 'deploy/studio', 'scripts',
                        'main.py', 'run.sh', 'pyproject.toml', 'README.md', 'PIPELINE.md'],
             'breeze': ['servers/breeze-tts'], 'qwen': ['servers/qwen3-tts'],
             'seed-vc': ['servers/seed-vc'], 'llm': ['servers/llama-cpp'],
             'desktop': ['desktop', 'docs/appimage-sandbox.md']}[kind]
    paths = [p for p in common + paths if (root / p).exists()]
    raw = subprocess.check_output(['git', 'archive', '--format=tar', 'HEAD', '--', *paths], cwd=root)
    with tarfile.open(fileobj=io.BytesIO(raw), mode='r:') as src, tarfile.open(dest / 'SOURCE.tar.gz', 'w:gz') as dst:
        for item in src:
            # Source only: separately licensed reference recordings are not duplicated.
            if Path(item.name).suffix.lower() in ('.wav', '.mp3', '.flac', '.safetensors', '.ckpt'):
                continue
            dst.addfile(item, src.extractfile(item) if item.isfile() else None)

def bundle(kind, dest, commit, root=ROOT, with_source=True):
    if kind not in TEXTS:
        raise ValueError(f'Unknown artifact kind: {kind}')
    dest.mkdir(parents=True, exist_ok=True)
    for name in sorted(set(['AGPL-3.0.txt', *TEXTS[kind]])):
        src, target = root / 'Legal/licenses' / name, dest / 'licenses' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, target, dirs_exist_ok=True)
        else:
            shutil.copy2(src, target)
    for name in ('USER_FREEDOM.md',):
        (dest / name).write_text((root / 'Legal' / name).read_text().replace('(../LICENSING.md)', '(LICENSE.md)'))
    (dest / 'LICENSE.md').write_text('''# Original AudioHearth code

Copyright (C) 2026 KonkTheBonk.

Original application and packaging code is licensed under the GNU Affero General
Public License, version 3 or (at your option) any later version. It is distributed
WITHOUT ANY WARRANTY, including merchantability or fitness for a particular purpose.
See [the complete licence](licenses/AGPL-3.0.txt). Third-party code, libraries,
models and media retain their own terms; this grant does not relicense them.

See [attribution](ATTRIBUTION.md), [project principles](USER_FREEDOM.md) and
[source information](SOURCE_CODE.md). No additional use restrictions are imposed.
''')
    texts = sorted(str(p.relative_to(dest)) for p in (dest / 'licenses').rglob('*') if p.is_file())
    (dest / 'ATTRIBUTION.md').write_text('# Attribution — ' + kind + '\n\n' + CREDITS[kind] + '\n\n## Included texts\n\n' + '\n'.join(f'- [{p}]({p})' for p in texts) + '\n\nAdditional package notices remain installed; see INSTALLED_NOTICES.md when provided.\n')
    (dest / 'SOURCE_CODE.md').write_text(f'''# Source information

Application / packaging source commit: `{commit}`.
Repository: https://github.com/KonkTheBonk/AudioHearth

SOURCE.tar.gz contains the relevant tracked application source and build/legal
material at this commit, so access does not depend on the GitHub repository.
It excludes local state, Git history, separately downloaded weights and reference
recordings. This archive is not Corresponding Source for every dependency binary.

Upstream llama.cpp source, where applicable:
https://github.com/ggml-org/llama.cpp/tree/972d2313bc0bf0a45f634f77d95c9fb03aeab12c

Installed package versions and notice paths are in INSTALLED_PACKAGES.json when
provided. Debian/Ubuntu copyright files commonly identify upstream sources;
Python and Conda metadata provide additional provenance. Exact third-party source
archives, patches and build material, native-library notices, historical Qwen
provenance and GPU redistribution/compatibility review remain outstanding.
Licence packaging does not assert completion of these obligations.
''')
    if with_source:
        source_archive(kind, dest, root)
    (dest / 'README.md').write_text('''# Licences and source

- [Original code licence](LICENSE.md)
- [Component attribution and included licence texts](ATTRIBUTION.md)
- [Source information and application source archive](SOURCE_CODE.md)
- Installed notices: INSTALLED_NOTICES.md and INSTALLED_PACKAGES.json in container builds.

Installed upstream notices remain in place. This directory describes the contents
of this artifact; it does not relicense its dependencies or separately downloaded
models. Outstanding source and third-party review items are stated in SOURCE_CODE.md.
''')

def verify(root):
    dest = root / 'app/Legal'
    for name in ('README.md', 'LICENSE.md', 'ATTRIBUTION.md', 'SOURCE_CODE.md',
                 'SOURCE.tar.gz', 'INSTALLED_NOTICES.md', 'INSTALLED_PACKAGES.json', 'licenses/AGPL-3.0.txt'):
        if not (dest / name).is_file():
            raise ValueError(f'Missing image legal file: {name}')
    data = json.loads((dest / 'INSTALLED_PACKAGES.json').read_text())
    for item in data['notice_files']:
        current = image_path(root, item['path'])
        if hashlib.sha256(current.read_bytes()).hexdigest() != item['sha256']:
            raise ValueError(f"Installed notice changed: {item['path']}")
    with tarfile.open(dest / 'SOURCE.tar.gz') as archive:
        members = archive.getnames()
        if not {'LICENSE', 'ATTRIBUTION.md', 'servers/images.json', 'servers/models.lock.json', 'servers/tools/legal.py'} <= set(members):
            raise ValueError('Incomplete original-source archive')
        if any(p.startswith(('/', 'local/', 'web/data/', '.git/')) or '..' in Path(p).parts for p in members):
            raise ValueError('Unexpected private/unsafe source archive path')
    print(f"Legal bundle verified: {len(data['notice_files'])} retained notice files; source archive present.", flush=True)


def mounted_inventory(image, dest, checking=False):
    existing = json.loads(output(['podman', 'image', 'mount', '--format', 'json']) or '[]')
    iid = output(['podman', 'image', 'inspect', '--format', '{{.Id}}', image]).removeprefix('sha256:')
    previous = next((x for x in existing if x.get('id', '').removeprefix('sha256:') == iid), None)
    mount = Path(previous['mountpoint'] if previous else output(['podman', 'image', 'mount', iid]))
    try:
        verify(mount) if checking else write_inventory(mount, dest)
    finally:
        if not previous:
            subprocess.run(['podman', 'image', 'unmount', iid], check=True, stdout=subprocess.DEVNULL)

def add_to_image(image, tag, commit):
    """Add a notice-only layer after a normal build; never run the image."""
    base = output(['podman', 'image', 'inspect', '--format', '{{.Id}}', tag])
    before = json.loads(output(['podman', 'image', 'inspect', tag]))[0]['Config']
    with tempfile.TemporaryDirectory(prefix='audiobook-legal-') as directory:
        context = Path(directory)
        dest = context / 'Legal'
        bundle(image['kind'], dest, commit)
        subprocess.run(['podman', 'unshare', sys.executable, str(Path(__file__).resolve()),
                        'inventory', '--image', base, '--output', str(dest)], check=True)
        (context / 'Containerfile').write_text(f'FROM {base}\nCOPY Legal/ /app/Legal/\n')
        subprocess.run(['podman', 'build', '--pull=never', '-f', str(context / 'Containerfile'), '-t', tag, str(context)], check=True)
        after = json.loads(output(['podman', 'image', 'inspect', tag]))[0]['Config']
        for key in ('Cmd', 'Entrypoint', 'Env', 'User', 'WorkingDir', 'ExposedPorts', 'Volumes', 'Healthcheck', 'StopSignal'):
            if before.get(key) != after.get(key):
                raise ValueError(f'Legal layer changed runtime setting: {key}')
        subprocess.run(['podman', 'unshare', sys.executable, str(Path(__file__).resolve()),
                        'verify', '--image', tag, '--output', str(dest)], check=True)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('inventory', 'bundle', 'verify'))
    parser.add_argument('--image')
    parser.add_argument('--kind', choices=TEXTS)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.command in ('inventory', 'verify'):
        if not args.image:
            parser.error('--image is required')
        mounted_inventory(args.image, args.output, checking=args.command == 'verify')
    else:
        if not args.kind:
            parser.error('--kind is required')
        bundle(args.kind, args.output, output(['git', 'rev-parse', 'HEAD']))

if __name__ == '__main__':
    main()
