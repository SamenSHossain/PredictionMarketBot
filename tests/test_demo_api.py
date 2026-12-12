import base64
from io import BytesIO
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from kalshiquant.demo_api import DemoClient, ExecutionError, RequestSigner, identifier, validate_demo_url


DEMO = 'https://external-api.demo.kalshi.co/trade-api/v2'


@skipUnless(importlib.util.find_spec('cryptography'), 'Install .[execution] to test real signing')
class SigningTests(TestCase):
    def test_rsa_pss_and_ed25519_sign_exact_path_without_query(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding, rsa, ed25519
        for key in [rsa.generate_private_key(public_exponent=65537, key_size=2048), ed25519.Ed25519PrivateKey.generate()]:
            signer = RequestSigner('test-key', key)
            with patch('kalshiquant.demo_api.time.time_ns', return_value=123456789000000):
                headers = signer.headers('get', '/trade-api/v2/portfolio/orders?limit=5')
            signature = base64.b64decode(headers['KALSHI-ACCESS-SIGNATURE'])
            message = b'123456789GET/trade-api/v2/portfolio/orders'
            if isinstance(key, ed25519.Ed25519PrivateKey):
                key.public_key().verify(signature, message)
            else:
                key.public_key().verify(signature, message, padding.PSS(
                    mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
            self.assertNotIn('test-key', repr(signer))

    def test_private_key_permissions_symlinks_and_malformed_pem_are_rejected(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ed25519
        key = ed25519.Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'key.pem'
            path.write_bytes(pem)
            path.chmod(0o600)
            self.assertIsInstance(RequestSigner.from_file('test-key', path), RequestSigner)
            path.chmod(0o644)
            with self.assertRaises(ExecutionError):
                RequestSigner.from_file('test-key', path)
            path.chmod(0o600)
            link = Path(directory) / 'link.pem'
            link.symlink_to(path)
            with self.assertRaises(ExecutionError):
                RequestSigner.from_file('test-key', link)
            path.write_text('secret malformed key material')
            with self.assertRaises(ExecutionError) as caught:
                RequestSigner.from_file('test-key', path)
            self.assertNotIn('secret malformed', str(caught.exception))


class TransportTests(TestCase):
    def test_decimal_market_tickers_are_valid_but_path_characters_are_not(self):
        ticker = 'KXHIGHNY-26DEC09-B50.5'
        self.assertEqual(identifier(ticker), ticker)
        client, signer = self.make_client()
        client._opener.open.return_value = BytesIO(json.dumps({'market': {'ticker': ticker}}).encode())
        self.assertEqual(client.market(ticker)['ticker'], ticker)
        self.assertTrue(client._opener.open.call_args.args[0].full_url.endswith('/markets/' + ticker))
        for value in ['..', '.', '../OTHER', 'A/B', 'A?key=value', 'A#fragment', 'A%2FB', 'A\r\nHeader: value']:
            with self.subTest(value=value), self.assertRaises(ExecutionError):
                identifier(value)

    def make_client(self):
        signer = Mock(identity='fake-key-identity')
        signer.headers.return_value = {'KALSHI-ACCESS-KEY': 'sensitive-test-key'}
        client = DemoClient(DEMO, signer)
        client._opener = Mock()
        return client, signer

    def test_exact_host_allowlist_rejects_production_and_url_tricks(self):
        for url in ['https://external-api.kalshi.com/trade-api/v2', 'http://external-api.demo.kalshi.co/trade-api/v2',
                    DEMO + '?host=demo', 'https://external-api.demo.kalshi.co.evil.test/trade-api/v2',
                    'https://evil@external-api.demo.kalshi.co/trade-api/v2', DEMO + '/extra']:
            with self.subTest(url=url), self.assertRaises(ExecutionError):
                validate_demo_url(url)

    def test_current_v2_create_route_is_signed_and_legacy_writes_are_blocked(self):
        client, signer = self.make_client()
        client._opener.open.return_value = BytesIO(b'{"order_id":"order-1"}')
        client.create({'ticker': 'TEST'})
        request = client._opener.open.call_args.args[0]
        self.assertEqual(request.full_url, DEMO + '/portfolio/events/orders')
        signer.headers.assert_called_once_with('POST', '/trade-api/v2/portfolio/events/orders')
        for path in ['/portfolio/orders', '/portfolio/subaccounts/transfer', '//evil.test/path']:
            with self.subTest(path=path), self.assertRaises(ExecutionError):
                client._request('POST', path, payload={})

    def test_redirect_and_timeout_never_retry_or_echo_secrets(self):
        for error in [HTTPError(DEMO, 302, 'sensitive-test-key', {}, BytesIO(b'secret response')),
                      URLError('sensitive-test-key')]:
            client, signer = self.make_client()
            client._opener.open.side_effect = error
            with self.assertRaises(ExecutionError) as caught:
                client.create({'ticker': 'TEST'})
            self.assertTrue(caught.exception.uncertain)
            self.assertNotIn('sensitive', str(caught.exception))
            self.assertEqual(client._opener.open.call_count, 1)

    def test_default_opener_has_no_environment_proxy_and_no_redirect_handler(self):
        from kalshiquant.demo_api import _NoRedirect
        from urllib.request import HTTPSHandler, ProxyHandler
        with patch('kalshiquant.demo_api.build_opener') as build:
            DemoClient(DEMO, Mock(identity='id'))
        handlers = build.call_args.args
        self.assertTrue(any(isinstance(h, _NoRedirect) for h in handlers))
        self.assertEqual(next(h.proxies for h in handlers if isinstance(h, ProxyHandler)), {})
        context = next(h._context for h in handlers if isinstance(h, HTTPSHandler))
        self.assertTrue(context.check_hostname)

    def test_paginated_account_reads_reject_incomplete_or_repeating_pages(self):
        client, signer = self.make_client()
        with patch.object(client, '_request', side_effect=[{'orders': [], 'cursor': 'repeat'}, {'orders': [], 'cursor': 'repeat'}]):
            with self.assertRaises(ExecutionError):
                client.orders(status='resting')
        with patch.object(client, '_request', return_value={'orders': []}):
            with self.assertRaises(ExecutionError):
                client.orders()
