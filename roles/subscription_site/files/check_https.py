#!/usr/bin/env python3
"""Check the intended TLS SNI and HTTP Host over loopback, using system CA trust."""
import socket
import ssl
import sys


def main():
    try:
        domain, port = sys.argv[1:]
        context = ssl.create_default_context()
        with socket.create_connection(('127.0.0.1', int(port)), timeout=10) as sock:
            with context.wrap_socket(sock, server_hostname=domain) as conn:
                conn.sendall(('HEAD /healthz HTTP/1.0\r\nHost: ' + domain
                              + '\r\nConnection: close\r\n\r\n').encode('ascii'))
                with conn.makefile('rb') as response:
                    line = response.readline(4096).split()
                    if len(line) < 2 or line[1] != b'204':
                        raise ValueError('Unexpected health response')
    except (OSError, ValueError):
        print('Subscription HTTPS check failed: verify the certificate, SNI and dedicated vhost', file=sys.stderr)
        return 2
    print('Subscription HTTPS vhost and certificate check passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
