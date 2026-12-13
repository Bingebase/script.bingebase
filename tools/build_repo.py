#!/usr/bin/env python3
"""Build the files of the Bingebase Kodi repository from this checkout.

    python3 tools/build_repo.py [OUTPUT_FOLDER] [--ref REF] [--base-url URL]

Writes, into OUTPUT_FOLDER (outside this git tree):

    addons.xml                 both add-ons' addon.xml
    addons.xml.md5             its MD5 (hex, nothing else)
    addons.xml.sha256          its SHA-256 (the repository add-on verifies this one)
    repository.bingebase.zip   the repository add-on under a fixed name, for install-from-zip
    script.bingebase/script.bingebase-<version>.zip (+ .sha256, icon.png)
    repository.bingebase/repository.bingebase-<version>.zip (+ .sha256, icon.png)

The add-ons come from git (REF, default HEAD), never from uncommitted files:
script.bingebase is `git archive REF` (.gitattributes keeps tools/, this
repository add-on, SUBMISSION.md and .gitignore out), repository.bingebase is
`git archive REF:repository.bingebase`. Every output is checked before the
script ends: one top folder per zip named after the add-on, addon.xml parses,
versions match the file names, the checksums match. Standard library only.
"""
import argparse
import hashlib
import io
import os
import subprocess
import sys
import tarfile
import time
import xml.etree.ElementTree as ET
import zipfile

# The one place the repository's address lives. The repository add-on's
# addon.xml carries this default; another value is written into its zip.
BASE_URL = 'https://bingebase.com/kodi/'
DEFAULT_OUTPUT = '/tmp/kodi-repo-out/'

ADDON_ID = 'script.bingebase'
REPO_ID = 'repository.bingebase'
STABLE_REPO_ZIP = 'repository.bingebase.zip'

# Never inside a zip Kodi installs (the official repository's checker rejects
# or warns about these), and neither is any hidden file or folder (a name
# starting with a dot: .git, .github, .gitignore, .DS_Store and the like).
FORBIDDEN_PARTS = ('__pycache__', 'tools', 'tests', REPO_ID)


def fail(message):
    sys.stderr.write('build_repo: {}\n'.format(message))
    sys.exit(1)


def git(root, *args):
    return subprocess.run(['git', '-C', root] + list(args), check=True,
                          stdout=subprocess.PIPE).stdout


def archive(root, treeish):
    """Files of `treeish` as [(path, bytes)], sorted."""
    data = git(root, 'archive', '--format=tar', treeish)
    files = []
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        for member in tar.getmembers():
            if member.isfile():
                files.append((member.name, tar.extractfile(member).read()))
    return sorted(files)


def addon_info(xml_bytes):
    root = ET.fromstring(xml_bytes)
    if root.tag != 'addon':
        fail('addon.xml has no <addon> root')
    return root.get('id'), root.get('version'), root


def write_zip(path, top, files, date_time):
    """Zip `files` under the single folder `top`, the layout Kodi installs.
    Fixed dates and order, so the same commit gives the same bytes."""
    folders = set()
    for name, _ in files:
        parts = name.split('/')[:-1]
        for i in range(1, len(parts) + 1):
            folders.add('/'.join(parts[:i]))
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        entries = [(top + '/', None)]
        entries += [('{}/{}/'.format(top, f), None) for f in sorted(folders)]
        entries += [('{}/{}'.format(top, name), data) for name, data in files]
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=date_time)
            if data is None:
                info.external_attr = (0o40755 << 16) | 0x10
                zf.writestr(info, b'')
            else:
                info.external_attr = 0o100644 << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, data)


def digest(data, algorithm):
    return hashlib.new(algorithm, data).hexdigest()


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = 'wb' if isinstance(data, bytes) else 'w'
    with open(path, mode) as handle:
        handle.write(data)


def strip_declaration(xml_text):
    text = xml_text.strip()
    if text.startswith('<?xml'):
        text = text[text.index('?>') + 2:].strip()
    return text


def check_files(addon_id, files):
    for name, _ in files:
        for part in name.split('/'):
            if part in FORBIDDEN_PARTS or part.startswith('.') or part.endswith('.pyc'):
                fail('{}: {} must not be in the zip'.format(addon_id, name))


def build_addon(out, addon_id, files, date_time):
    xml = dict(files).get('addon.xml')
    if xml is None:
        fail('{}: no addon.xml'.format(addon_id))
    found_id, version, root = addon_info(xml)
    if found_id != addon_id or not version:
        fail('{}: addon.xml says id {} version {}'.format(addon_id, found_id, version))
    check_files(addon_id, files)
    folder = os.path.join(out, addon_id)
    os.makedirs(folder, exist_ok=True)
    zip_path = os.path.join(folder, '{}-{}.zip'.format(addon_id, version))
    write_zip(zip_path, addon_id, files, date_time)
    with open(zip_path, 'rb') as handle:
        write(zip_path + '.sha256', digest(handle.read(), 'sha256') + '\n')
    # Art Kodi shows while browsing the repository: <datadir>/<id>/<asset>.
    by_name = dict(files)
    for asset in root.iter('assets'):
        for element in asset:
            if element.text and element.text.strip() in by_name:
                write(os.path.join(folder, element.text.strip()), by_name[element.text.strip()])
    return version, xml.decode('utf-8'), zip_path


def verify(out, built):
    """Re-read everything written and check it the way Kodi reads it."""
    with open(os.path.join(out, 'addons.xml'), 'rb') as handle:
        index = handle.read()
    root = ET.fromstring(index)
    listed = {a.get('id'): a.get('version') for a in root.findall('addon')}
    for algorithm in ('md5', 'sha256'):
        with open(os.path.join(out, 'addons.xml.' + algorithm)) as handle:
            if handle.read().strip() != digest(index, algorithm):
                fail('addons.xml.{} does not match addons.xml'.format(algorithm))
    for addon_id, version, zip_path in built:
        if listed.get(addon_id) != version:
            fail('addons.xml lists {} {}, the zip is {}'.format(addon_id, listed.get(addon_id), version))
        with open(zip_path, 'rb') as handle:
            data = handle.read()
        with open(zip_path + '.sha256') as handle:
            if handle.read().strip() != digest(data, 'sha256'):
                fail('{}.sha256 does not match'.format(zip_path))
        with zipfile.ZipFile(zip_path) as zf:
            if zf.testzip() is not None:
                fail('{} is damaged'.format(zip_path))
            tops = {name.split('/')[0] for name in zf.namelist()}
            if tops != {addon_id}:
                fail('{} has top folders {}'.format(zip_path, sorted(tops)))
            inner_id, inner_version, _ = addon_info(zf.read(addon_id + '/addon.xml'))
            if (inner_id, inner_version) != (addon_id, version):
                fail('{} holds {} {}'.format(zip_path, inner_id, inner_version))
    repo_zip = os.path.join(out, STABLE_REPO_ZIP)
    with zipfile.ZipFile(repo_zip) as zf:
        repo_xml = zf.read(REPO_ID + '/addon.xml').decode('utf-8')
    for tag in ('info', 'checksum', 'datadir'):
        element = ET.fromstring(repo_xml).find('.//dir/' + tag)
        if element is None or not element.text.startswith(BASE_URL):
            fail('repository add-on <{}> does not start with {}'.format(tag, BASE_URL))
    return listed


def main():
    global BASE_URL
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('output', nargs='?', default=DEFAULT_OUTPUT)
    parser.add_argument('--ref', default='HEAD', help='git commit or tag to build (default HEAD)')
    parser.add_argument('--base-url', default=BASE_URL, help='repository address (default {})'.format(BASE_URL))
    args = parser.parse_args()
    if not args.base_url.endswith('/'):
        args.base_url += '/'

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    top = git(root, 'rev-parse', '--show-toplevel').decode().strip()
    out = os.path.realpath(args.output)
    if os.path.commonpath([out, os.path.realpath(top)]) == os.path.realpath(top):
        fail('the output folder must be outside the git tree ({})'.format(top))
    if git(root, 'status', '--porcelain', '--untracked-files=no').strip() and args.ref == 'HEAD':
        sys.stderr.write('build_repo: note: uncommitted changes are not in the build (it uses {})\n'.format(args.ref))
    os.makedirs(out, exist_ok=True)

    commit_time = int(git(root, 'log', '-1', '--format=%ct', args.ref).strip())
    date_time = time.gmtime(max(commit_time, 315532800))[:6]  # zip dates start in 1980

    addon_files = archive(root, args.ref)
    repo_files = archive(root, '{}:{}'.format(args.ref, REPO_ID))
    if args.base_url != BASE_URL:
        repo_files = [(name, data.replace(BASE_URL.encode(), args.base_url.encode()) if name == 'addon.xml' else data)
                      for name, data in repo_files]
        BASE_URL = args.base_url

    built = []
    entries = []
    for addon_id, files in ((ADDON_ID, addon_files), (REPO_ID, repo_files)):
        version, xml, zip_path = build_addon(out, addon_id, files, date_time)
        built.append((addon_id, version, zip_path))
        entries.append(strip_declaration(xml))
        if addon_id == REPO_ID:
            with open(zip_path, 'rb') as handle:
                write(os.path.join(out, STABLE_REPO_ZIP), handle.read())

    index = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n'
             + '\n'.join(entries) + '\n</addons>\n').encode('utf-8')
    write(os.path.join(out, 'addons.xml'), index)
    write(os.path.join(out, 'addons.xml.md5'), digest(index, 'md5') + '\n')
    write(os.path.join(out, 'addons.xml.sha256'), digest(index, 'sha256') + '\n')

    listed = verify(out, built)
    print('Built {} from {} into {}'.format(
        ', '.join('{} {}'.format(k, v) for k, v in sorted(listed.items())), args.ref, out))
    print('addons.xml md5 {}'.format(digest(index, 'md5')))
    print('Upload order: the zips (with .sha256 and icons), then addons.xml, then addons.xml.md5 and addons.xml.sha256 last.')


if __name__ == '__main__':
    main()
