"""Exercise publication preflight against conflicts nginx -t alone can miss."""
import importlib.util
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'subscription_nginx_check',
    ROOT / 'roles/subscription_site/files/check_nginx_layout.py',
)
layout = importlib.util.module_from_spec(spec)
spec.loader.exec_module(layout)

BASE = '''# configuration file /etc/nginx/nginx.conf:
user www-data;
events { worker_connections 1024; }
http {
    include /etc/nginx/conf.d/*.conf;
    include /etc/nginx/sites-enabled/*;
}
stream { include /etc/nginx/stream-enabled/*.conf; }
'''
STREAM = '''# configuration file /etc/nginx/stream-enabled/vpn.conf:
server { listen 443; ssl_preread on; proxy_pass $backend; }
'''
EXISTING_TLS = '''# configuration file /etc/nginx/sites-enabled/default:
server { listen 127.0.0.1:9443 ssl; server_name cover.example.com; }
'''
OWN_DIRECT = '''# configuration file /etc/nginx/sites-enabled/zz-vpnctl-subscriptions.conf:
server { listen 443 ssl; server_name sub.example.com; }
'''
OWN_SHARED = OWN_DIRECT.replace('listen 443 ssl', 'listen 127.0.0.1:9443 ssl')
NGINX_SOCKET = 'LISTEN 0 511 0.0.0.0:443 0.0.0.0:* users:(("nginx",pid=1,fd=8))'


class SubscriptionNginxPreflightTests(unittest.TestCase):
    def test_existing_stream_and_https_are_allowed_in_loopback_mode(self):
        layout.check_layout(BASE + STREAM + EXISTING_TLS, NGINX_SOCKET,
                            'sub.example.com', '127.0.0.1:9443')

    def test_cross_module_public_port_conflict_is_rejected_before_reload(self):
        for config in (BASE + STREAM, BASE + STREAM + OWN_DIRECT):
            with self.subTest(config=config), self.assertRaises(ValueError):
                layout.check_layout(config, '', 'sub.example.com', '443')

    def test_own_direct_listener_can_be_updated(self):
        layout.check_layout(BASE + OWN_DIRECT, NGINX_SOCKET, 'sub.example.com', '443')

    def test_public_listener_from_another_process_is_rejected(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE + OWN_DIRECT, NGINX_SOCKET.replace('nginx', 'xray'),
                                'sub.example.com', '443')
        with self.assertRaises(ValueError):
            layout.check_layout(BASE, NGINX_SOCKET, 'sub.example.com', '443')

    def test_existing_vhost_with_same_or_wildcard_domain_is_rejected(self):
        for name in ('sub.example.com', '*.example.com', '.example.com', 'sub.*', '~.*'):
            config = BASE + EXISTING_TLS.replace('cover.example.com', name)
            with self.subTest(name=name), self.assertRaises(ValueError):
                layout.check_layout(config, '', 'sub.example.com', '127.0.0.1:9443')

    def test_non_tls_loopback_listener_is_rejected(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE + EXISTING_TLS.replace('9443 ssl', '9443'), '',
                                'sub.example.com', '127.0.0.1:9443')

    def test_tls_stream_listener_on_shared_port_is_rejected(self):
        config = BASE + STREAM.replace('listen 443;', 'listen 127.0.0.1:9443 ssl;')
        with self.assertRaises(ValueError):
            layout.check_layout(config, '', 'sub.example.com', '127.0.0.1:9443')

    def test_other_process_on_shared_port_is_rejected(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE + EXISTING_TLS, '', 'sub.example.com',
                                '127.0.0.1:9443', NGINX_SOCKET.replace('nginx', 'xray'))

    def test_old_implicit_default_is_preserved_before_and_after_install(self):
        layout.check_layout(BASE + EXISTING_TLS, '', 'sub.example.com', '127.0.0.1:9443')
        layout.check_layout(BASE + EXISTING_TLS + OWN_SHARED, '',
                            'sub.example.com', '127.0.0.1:9443')

    def test_candidate_that_loads_before_old_default_is_rejected(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE + OWN_SHARED + EXISTING_TLS, '',
                                'sub.example.com', '127.0.0.1:9443')

    def test_later_site_filename_and_custom_include_layout_require_review(self):
        for config in (
            BASE + EXISTING_TLS.replace('sites-enabled/default', 'sites-enabled/zzz-decoy'),
            BASE.replace('include /etc/nginx/sites-enabled/*;',
                         'include /etc/nginx/sites-enabled/*; server { listen 80; }'),
            BASE.replace('include /etc/nginx/sites-enabled/*;', ''),
        ):
            with self.subTest(config=config), self.assertRaises(ValueError):
                layout.check_layout(config, '', 'sub.example.com', '127.0.0.1:9443')

    def test_exact_listener_cannot_replace_wildcard_default(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE + EXISTING_TLS.replace('127.0.0.1:9443', '9443'), '',
                                'sub.example.com', '127.0.0.1:9443')

    def test_wrong_worker_user_is_rejected_before_private_files_are_published(self):
        with self.assertRaises(ValueError):
            layout.check_layout(BASE.replace('user www-data;', 'user nginx;'), '',
                                'sub.example.com', '127.0.0.1:9443')

    def test_comments_and_quoted_punctuation_do_not_hide_listeners(self):
        config = (BASE + '# listen 443;\n' +
                  'http { log_format sample "a;#{}"; server { listen 443 ssl; } }\n')
        with self.assertRaises(ValueError):
            layout.check_layout(config, '', 'sub.example.com', '443')


if __name__ == '__main__':
    unittest.main()
