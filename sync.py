#!/usr/bin/env python3
"""Publish a consistent Multica pair to a private registry, then move its pointer."""

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile


LABEL = 'io.multica.mirror.catalog'
SOURCE = 'ghcr.io/multica-ai/'


def run(*command):
    return subprocess.run(list(command), check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=1800).stdout


def skopeo(action, *args):
    authfile = os.environ.get('REGISTRY_AUTH_FILE')
    auth = ['--authfile', authfile] if authfile else []
    return run('skopeo', action, *auth, *args)


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def source_image(name, platform):
    source = SOURCE + name
    raw = skopeo('inspect', '--raw', 'docker://' + source + ':latest')
    document = json.loads(raw)
    if 'manifests' in document:
        os_name, arch = platform.split('/')
        candidates = [m for m in document['manifests']
                      if m.get('platform', {}).get('os') == os_name
                      and m.get('platform', {}).get('architecture') == arch
                      and m.get('platform', {}).get('variant', '') in ('', 'v8')]
        if len(candidates) != 1:
            raise ValueError('source has no unique platform manifest: ' + name)
        selected = candidates[0]['digest']
        if not re.fullmatch(r'sha256:[0-9a-f]{64}', selected):
            raise ValueError('invalid source digest')
        raw = skopeo('inspect', '--raw', 'docker://' + source + '@' + selected)
        if digest(raw) != selected:
            raise ValueError('source manifest digest mismatch')
    selected = digest(raw)
    config = json.loads(skopeo('inspect', '--config', 'docker://' + source + '@' + selected))
    if config.get('os') != platform.split('/')[0] or config.get('architecture') != platform.split('/')[1]:
        raise ValueError('source image platform mismatch: ' + name)
    labels = config.get('config', {}).get('Labels') or {}
    return source, selected, labels


def published_catalog(marker, platform):
    """Return the catalog currently behind :current, or None when it is absent."""
    try:
        config = json.loads(skopeo('inspect', '--config', 'docker://' + marker + ':current'))
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None
    label = (config.get('config', {}).get('Labels') or {}).get(LABEL)
    if not isinstance(label, str):
        return None
    try:
        data = json.loads(label)
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get('platform') != platform:
        return None
    return data


def destination_intact(repository, sha):
    """A deleted or emptied repository must not look like an unchanged publish."""
    try:
        return digest(skopeo('inspect', '--raw', 'docker://' + repository + '@' + sha)) == sha
    except (subprocess.CalledProcessError, OSError):
        return False


def build_catalog(marker, platform, catalog, tag):
    with tempfile.TemporaryDirectory(prefix='multica-catalog-') as folder:
        content = json.dumps(catalog, separators=(',', ':'))
        pathlib.Path(folder, 'Dockerfile').write_text(
            'FROM scratch\nLABEL ' + LABEL + '=' + json.dumps(content) + '\nCMD ["/catalog"]\n',
            encoding='utf-8'
        )
        run('docker', 'build', '--platform', platform, '-t', marker + ':' + tag, folder)
    run('docker', 'push', marker + ':' + tag)


def publish(prefix, platform, release):
    if not re.fullmatch(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9][a-z0-9._/-]*', prefix):
        raise ValueError('invalid destination registry/namespace')
    if platform not in ('linux/amd64', 'linux/arm64'):
        raise ValueError('unsupported platform')
    if not re.fullmatch(r'sync-[0-9]+-[0-9]+', release):
        raise ValueError('invalid release tag')

    names = ('multica-backend', 'multica-web')
    images = [source_image(name, platform) for name in names]
    versions = [i[2].get('org.opencontainers.image.version', '') for i in images]
    revisions = [i[2].get('org.opencontainers.image.revision', '') for i in images]
    if versions[0] != versions[1] or not re.fullmatch(r'v?[0-9][0-9A-Za-z.+_-]{0,127}', versions[0]):
        raise ValueError('backend/frontend version mismatch or missing version')
    if revisions[0] != revisions[1] or not re.fullmatch(r'[0-9a-fA-F]{7,64}', revisions[0]):
        raise ValueError('backend/frontend revision mismatch or missing revision')

    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    marker = prefix + '/multica-catalog'
    entries = {'backend': {'repository': prefix + '/' + names[0], 'digest': images[0][1]},
               'frontend': {'repository': prefix + '/' + names[1], 'digest': images[1][1]}}

    previous = published_catalog(marker, platform)
    unchanged = (
        previous is not None
        and previous.get('version') == versions[0]
        and previous.get('revision') == revisions[0]
        and all(previous.get(role, {}).get('repository') == entries[role]['repository']
                and previous.get(role, {}).get('digest') == entries[role]['digest']
                for role in entries)
        and all(destination_intact(entries[role]['repository'], entries[role]['digest'])
                for role in entries)
    )

    if unchanged:
        # Nothing new upstream: only refresh the timestamp so the catalog cannot expire,
        # and reuse the existing release tag instead of creating one per day.
        catalog = {'schema': 1, 'release': previous['release'], 'synced_at': stamp,
                   'platform': platform, 'version': versions[0], 'revision': revisions[0],
                   'changed': False,
                   'backend': entries['backend'], 'frontend': entries['frontend']}
        build_catalog(marker, platform, catalog, 'current')
        return catalog

    catalog = {'schema': 1, 'release': release, 'synced_at': stamp,
               'platform': platform, 'version': versions[0], 'revision': revisions[0],
               'changed': True}
    for role, image in zip(('backend', 'frontend'), images):
        entry = entries[role]
        skopeo('copy', '--preserve-digests', 'docker://' + image[0] + '@' + entry['digest'],
               'docker://' + entry['repository'] + ':' + release)
        actual = digest(skopeo('inspect', '--raw', 'docker://' + entry['repository'] + ':' + release))
        if actual != entry['digest']:
            raise ValueError('destination digest mismatch: ' + role)
        catalog[role] = entry

    # No running containers and no dependency on a base image for this metadata image.
    build_catalog(marker, platform, catalog, release)
    run('docker', 'tag', marker + ':' + release, marker + ':current')
    # This is the publication boundary. Failed copies cannot change this tag.
    run('docker', 'push', marker + ':current')
    return catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', required=True, help='ACR registry/namespace')
    parser.add_argument('--platform', default='linux/amd64')
    parser.add_argument('--release', required=True, help='sync-<run-id>-<attempt>')
    args = parser.parse_args()
    try:
        print(json.dumps(publish(args.prefix, args.platform, args.release), indent=2))
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        message = str(exc)
        if isinstance(exc, subprocess.CalledProcessError):
            message = exc.stderr.decode('utf-8', errors='replace')[-1800:]
        print('Sync failed; current pointer was not intentionally advanced: ' + message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
