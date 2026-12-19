import os
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from telebot import TeleBot

_tmp = tempfile.TemporaryDirectory()
with patch.dict(os.environ, {
    'BOT_TOKEN': '123456:example-test-token', 'FLASK_SECRET_KEY': 't' * 40,
    'ADMIN_LOGIN_CODE': '', 'ADMIN_TG_ID': '999', 'SESSION_COOKIE_SECURE': '0',
    'WALLET_DB_PATH': os.path.join(_tmp.name, 'bootstrap.db'),
}):
    import app as wallet


class WalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'test.db')
        config = patch.object(wallet, 'DB_PATH', self.path)
        config.start()
        self.addCleanup(config.stop)
        self.notify = patch.object(TeleBot, 'send_message', autospec=True)
        self.notify.start()
        self.addCleanup(self.notify.stop)
        wallet.app.config['TESTING'] = True
        wallet.init_db()
        with sqlite3.connect(self.path) as db:
            db.executemany(
                'INSERT INTO users (id, tg_id, username, wallet_address, balance) VALUES (?, ?, ?, ?, ?)',
                [(1, 101, 'sender', 'W1', 100), (2, 102, 'recipient', 'W2', 10)]
            )
        self.client = wallet.app.test_client()

    def login_as_sender(self):
        with self.client.session_transaction() as state:
            state.update(user_id=1, username='sender')

    def test_base_settings_are_not_duplicated_on_restart(self):
        wallet.init_db()
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM settings').fetchone()[0], 1)

    def test_admin_requires_configured_code(self):
        self.assertEqual(self.client.get('/admin/get_data').status_code, 401)
        good = 'a' * 32
        with patch.object(wallet, 'ADMIN_LOGIN_CODE', good):
            self.assertEqual(self.client.post('/login', data={'username': good}).location, '/admin')
            self.assertEqual(self.client.get('/admin/get_data').status_code, 200)

    def test_login_code_consumed_on_success(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO login_codes (code, username) VALUES ('TESTCODE', 'sender')")
        with self.client.session_transaction() as state:
            state.update(username='sender', step='code')
        with patch.object(wallet, 'render_template', return_value='ok'):
            self.assertEqual(self.client.post('/login', data={'code': 'TESTCODE'}).status_code, 200)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM login_codes').fetchone()[0], 0)

    def test_transfer_writes_both_balances_and_both_history_rows(self):
        self.login_as_sender()
        result = self.client.post('/transfer', json={'recipient_address': 'W2', 'amount': 25})
        self.assertEqual(result.status_code, 200)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT balance FROM users ORDER BY id').fetchall(), [(75,), (35,)])
            self.assertEqual(db.execute('SELECT transaction_type, amount FROM transactions ORDER BY id').fetchall(),
                             [('transfer_out', 25), ('transfer_in', 25)])

    def test_transfer_rolls_back_if_history_write_is_not_possible(self):
        self.login_as_sender()
        with patch.object(wallet, 'add_transaction', side_effect=sqlite3.OperationalError('test')):
            result = self.client.post('/transfer', json={'recipient_address': 'W2', 'amount': 25})
        self.assertEqual(result.status_code, 500)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT balance FROM users ORDER BY id').fetchall(), [(100,), (10,)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM transactions').fetchone()[0], 0)

    def test_transfer_rejects_malformed_amount(self):
        self.login_as_sender()
        for amount in ('NaN', 'Infinity', -1, True, {}):
            with self.subTest(amount=amount):
                response = self.client.post('/transfer', json={'recipient_address': 'W2', 'amount': amount})
                self.assertEqual(response.status_code, 400)

    def test_avatar_requires_a_session(self):
        self.assertEqual(self.client.get('/avatar').status_code, 404)

    def test_confirmed_deposit_is_credited_once(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO deposit_requests (id, user_id, amount) VALUES (10, 1, 25)")
        message = SimpleNamespace(chat=SimpleNamespace(id=999), text='/confirm_10')
        wallet.confirm_deposit(message)
        wallet.confirm_deposit(message)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT balance FROM users WHERE id=1').fetchone()[0], 125)
            self.assertEqual(db.execute('SELECT status FROM deposit_requests WHERE id=10').fetchone()[0], 'confirmed')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type='deposit'").fetchone()[0], 1)
