#!/usr/bin/env python3
"""Read-only NGINX ownership and port checks; never print configuration contents."""
import fnmatch
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys

MAIN_CONFIG = '/etc/nginx/nginx.conf'
SITES_DIRECTORY = '/etc/nginx/sites-enabled'
SITE_PATTERN = SITES_DIRECTORY + '/*'
OWN_VHOST = SITES_DIRECTORY + '/zz-vpnctl-subscriptions.conf'


def config_records(config):
    """Read scopes/includes for the supported distribution layout; fail closed.

    This intentionally does not try to support arbitrary NGINX installations.
    The files are already syntax-checked by nginx -T. Quotes/comments and block
    scopes suffice to distinguish HTTP from stream and find the final include.
    """
    source = None
    chunks = []
    lines = []
    for line in config.splitlines():
        if line.startswith('# configuration file ') and line.endswith(':'):
            chunks.append((source, '\n'.join(lines)))
            source = line[len('# configuration file '):-1]
            lines = []
        else:
            lines.append(line)
    chunks.append((source, '\n'.join(lines)))
    parsed = {}
    for source, text in chunks:
        if source is None:
            continue
        lexer = shlex.shlex(text, posix=True, punctuation_chars='{};')
        lexer.whitespace_split = True
        lexer.commenters = '#'
        directive = []
        scope = ()
        records = []
        for token in lexer:
            if token and all(c in '{};' for c in token):
                for punctuation in token:
                    if punctuation == '{':
                        if not directive:
                            raise ValueError('Unsupported NGINX block layout')
                        records.append((scope, directive, True))
                        scope += (directive[0],)
                        directive = []
                    elif punctuation == ';':
                        if directive:
                            records.append((scope, directive, False))
                        directive = []
                    else:
                        if directive or not scope:
                            raise ValueError('Unsupported NGINX block layout')
                        scope = scope[:-1]
            else:
                directive.append(token)
        if scope or directive:
            raise ValueError('Unsupported NGINX block layout')
        parsed[source] = records
    return parsed


def include_pattern(argument):
    return os.path.normpath(argument if argument.startswith('/') else '/etc/nginx/' + argument)


def scoped_directives(parsed):
    """Resolve include contexts without displaying any configuration values."""
    contexts = {MAIN_CONFIG: ()}
    queue = [MAIN_CONFIG]
    while queue:
        source = queue.pop()
        for scope, directive, block in parsed[source]:
            combined = contexts[source] + scope
            yield source, combined, directive, block
            if directive[0] == 'include' and len(directive) == 2:
                pattern = include_pattern(directive[1])
                for child in parsed:
                    if fnmatch.fnmatchcase(child, pattern):
                        if child in contexts and contexts[child] != combined:
                            raise ValueError('Unsupported NGINX include layout')
                        if child not in contexts:
                            contexts[child] = combined
                            queue.append(child)
    if set(parsed) != set(contexts):
        raise ValueError('Unsupported NGINX include layout')


def check_site_order(parsed):
    records = parsed.get(MAIN_CONFIG, [])
    http = [(tokens, block) for scope, tokens, block in records if scope == ('http',)]
    if not http or http[-1] != (['include', SITE_PATTERN], False):
        raise ValueError('The main http block must end with include /etc/nginx/sites-enabled/*; review custom layout')
    includes = [(source, scope, tokens) for source, rows in parsed.items()
                for scope, tokens, _ in rows if tokens[0] == 'include'
                and len(tokens) == 2 and fnmatch.fnmatchcase(OWN_VHOST, include_pattern(tokens[1]))]
    if includes != [(MAIN_CONFIG, ('http',), ['include', SITE_PATTERN])]:
        raise ValueError('The subscription vhost must be included exactly once by the final sites-enabled include')
    sites = [source for source in parsed if str(Path(source).parent) == SITES_DIRECTORY]
    if any(not Path(source).name.isascii() or source > OWN_VHOST for source in sites):
        raise ValueError('The managed subscription filename must sort after all existing sites-enabled files')
    # Re-run after writing the candidate to verify the actual nginx -T order,
    # before a reload can change an implicit HTTPS default server.
    if OWN_VHOST in sites and sites[-1] != OWN_VHOST:
        raise ValueError('The subscription vhost would load before an existing HTTPS site')


def check_layout(config, sockets, domain, listen, shared_sockets=''):
    parsed = config_records(config)
    check_site_order(parsed)
    own_public_listener = False
    worker_seen = False
    shared_http = []
    for source, context, directive, block in scoped_directives(parsed):
        if directive[0] == 'user':
            if directive[1:] not in (['www-data'], ['www-data', 'www-data']):
                raise ValueError('NGINX must use the www-data worker user/group for this publisher')
            worker_seen = True
        if directive[0] == 'server_name' and source != OWN_VHOST:
            names = directive[1:]
            if domain in names:
                raise ValueError('The subscription domain already belongs to another NGINX vhost')
            # Refuse potentially matching wildcard/regex names instead of
            # silently choosing another site's certificate or route.
            for name in names:
                if name.startswith('~'):
                    raise ValueError('Review regex server names before adding this subscription vhost')
                if name.startswith('*.') and domain.endswith(name[1:]):
                    raise ValueError('The subscription domain overlaps an existing wildcard vhost')
                if name.startswith('.') and (domain == name[1:] or domain.endswith(name)):
                    raise ValueError('The subscription domain overlaps an existing wildcard vhost')
                if name.endswith('.*') and domain.startswith(name[:-1]):
                    raise ValueError('The subscription domain overlaps an existing wildcard vhost')
        if directive[0] != 'listen' or len(directive) < 2:
            continue
        address, options = directive[1], directive[2:]
        port = address.rsplit(':', 1)[-1]
        if listen == '443' and port == '443':
            if source != OWN_VHOST or address != '443' or 'ssl' not in options:
                raise ValueError('Public port 443 is already configured elsewhere; use the loopback mode')
            own_public_listener = True
        if listen == '127.0.0.1:9443' and port == '9443':
            if not context or context[0] != 'http' or 'ssl' not in options:
                raise ValueError('Port 9443 must belong to HTTP TLS, not a stream listener')
            if source != OWN_VHOST:
                shared_http.append(address)
    if shared_http and '127.0.0.1:9443' not in shared_http:
        raise ValueError('Adding an exact loopback listener would change an existing wildcard/default HTTPS binding')
    if not worker_seen:
        raise ValueError('An explicit www-data NGINX worker user is required')
    if listen == '443' and sockets.strip():
        if not own_public_listener:
            raise ValueError('Public TCP port 443 is already occupied; use the loopback mode')
        if any('"nginx"' not in line for line in sockets.splitlines() if line.strip()):
            raise ValueError('Another process owns a public TCP 443 listener')
    if listen == '127.0.0.1:9443' and any('"nginx"' not in line
            for line in shared_sockets.splitlines() if line.strip()):
        raise ValueError('Another process owns a TCP 9443 listener')


def check_parent_directories():
    for target in (Path(SITES_DIRECTORY), Path('/usr/local/libexec')):
        for path in [*reversed(target.parents), target]:
            try:
                info = path.lstat()
            except FileNotFoundError:
                if path == Path('/usr/local/libexec'):
                    continue
                raise ValueError('Required NGINX configuration directory is absent') from None
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError('Configuration/helper parent directories must be real root-owned directories without group/other write access')


def main():
    try:
        domain, listen = sys.argv[1:]
        result = subprocess.run(['nginx', '-T'], capture_output=True, text=True, check=True)
        sockets = subprocess.run(
            ['ss', '-H', '-tlnp', '( sport = :443 )'],
            capture_output=True, text=True, check=True,
        )
        shared_sockets = subprocess.run(
            ['ss', '-H', '-tlnp', '( sport = :9443 )'],
            capture_output=True, text=True, check=True,
        )
        check_layout(result.stdout, sockets.stdout, domain, listen, shared_sockets.stdout)
        check_parent_directories()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Do not print subprocess stderr or config: either may contain secrets.
        message = str(exc) if isinstance(exc, ValueError) else 'Unable to inspect NGINX or listening ports'
        print('Subscription preflight: ' + message, file=sys.stderr)
        return 2
    print('Subscription NGINX ownership and listener checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
