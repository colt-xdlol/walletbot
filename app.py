import os
import json
import hmac
import math
import re
import secrets
import string
import time
import sqlite3
import threading
import hashlib
from contextlib import closing
from html import escape
from io import BytesIO
from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_file, abort
from telebot import TeleBot

app = Flask(__name__, template_folder='templates', static_folder='static')
app_secret = os.environ.get('FLASK_SECRET_KEY', '')
if len(app_secret) < 32:
    raise RuntimeError('Set FLASK_SECRET_KEY to a secret of at least 32 characters.')
app.config.update(
    SECRET_KEY=app_secret,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '1') != '0',
)

BOT_TOKEN = os.environ.get('BOT_TOKEN', '').strip()
if ':' not in BOT_TOKEN:
    raise RuntimeError('Set BOT_TOKEN to the token from BotFather.')
bot = TeleBot(BOT_TOKEN)

ADMIN_TG_ID = int(os.environ.get('ADMIN_TG_ID', '0'))
ADMIN_LOGIN_CODE = os.environ.get('ADMIN_LOGIN_CODE', '')
if ADMIN_LOGIN_CODE and not re.fullmatch(r'[a-z0-9_-]{32,128}', ADMIN_LOGIN_CODE):
    raise RuntimeError('ADMIN_LOGIN_CODE must be 32–128 lowercase URL-safe characters.')
DB_PATH = os.environ.get('WALLET_DB_PATH', 'wallet.db')


def connect_db():
    return sqlite3.connect(DB_PATH, timeout=5)


def read_json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def positive_amount(value):
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) and amount > 0 else None


def init_db():
    conn = connect_db()
    c = conn.cursor()
    
    c.execute('''CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER,
        username TEXT UNIQUE,
        first_name TEXT,
        password_hash TEXT,
        wallet_address TEXT UNIQUE,
        balance REAL DEFAULT 0.0,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        banned INTEGER DEFAULT 0
    )''')
    
    c.execute("PRAGMA table_info(users)")
    columns = [column[1] for column in c.fetchall()]
    
    if 'password_hash' not in columns:
        try:
            c.execute("ALTER TABLE users ADD COLUMN password_hash TEXT")
        except Exception as e:
            print(f"Ошибка добавления колонки password_hash: {e}")
    
    if 'wallet_address' not in columns:
        try:
            c.execute("ALTER TABLE users ADD COLUMN wallet_address TEXT UNIQUE")
        except Exception as e:
            print(f"Ошибка добавления колонки wallet_address: {e}")
    
    if 'start_count' not in columns:
        try:
            c.execute("ALTER TABLE users ADD COLUMN start_count INTEGER DEFAULT 0")
        except Exception as e:
            print(f"Ошибка добавления колонки start_count: {e}")
    
    c.execute('''CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        transaction_type TEXT NOT NULL,
        amount REAL NOT NULL,
        description TEXT,
        status TEXT DEFAULT 'completed',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users (id)
    )''')
    
    c.execute('''CREATE TABLE IF NOT EXISTS login_codes (
        code TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )''')
    
    c.execute('''CREATE TABLE IF NOT EXISTS settings (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        min_deposit REAL DEFAULT 10.0,
        max_deposit REAL DEFAULT 100000.0,
        min_withdraw REAL DEFAULT 50.0,
        max_withdraw REAL DEFAULT 50000.0
    )''')
    
    c.execute("INSERT OR IGNORE INTO settings (id) VALUES (1)")
    
    c.execute('''CREATE TABLE IF NOT EXISTS deposit_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        amount REAL NOT NULL,
        status TEXT DEFAULT 'pending',
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users (id)
    )''')
    
    conn.commit()
    conn.close()
    print("База данных инициализирована")

init_db()

def generate_code():
    return ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(8))

def generate_wallet_address():
    return 'W' + ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(15))

def get_or_create_wallet_address(user_id):
    conn = connect_db()
    c = conn.cursor()
    try:
        c.execute("SELECT wallet_address FROM users WHERE id = ?", (user_id,))
        result = c.fetchone()
        
        if result and result[0]:
            return result[0]
        
        while True:
            address = generate_wallet_address()
            try:
                c.execute("UPDATE users SET wallet_address = ? WHERE id = ?", (address, user_id))
                conn.commit()
                return address
            except sqlite3.IntegrityError:
                continue
    finally:
        conn.close()

def hash_password(password):
    return hashlib.sha256(password.encode()).hexdigest()

@app.get('/avatar')
def avatar():
    user_id = session.get('user_id')
    if not user_id:
        abort(404)
    with closing(connect_db()) as conn:
        row = conn.execute('SELECT tg_id FROM users WHERE id = ? AND banned = 0', (user_id,)).fetchone()
    if not row or not row[0]:
        abort(404)
    try:
        photos = bot.get_user_profile_photos(row[0], limit=1)
        if photos.total_count > 0:
            file = bot.get_file(photos.photos[0][0].file_id)
            # Never expose the authenticated Telegram file URL to the browser.
            if file.file_path and file.file_path.lower().endswith(('.jpg', '.jpeg')):
                content = bot.download_file(file.file_path)
                if content:
                    response = send_file(BytesIO(content), mimetype='image/jpeg')
                    response.headers['Cache-Control'] = 'private, no-store'
                    return response
    except Exception:
        app.logger.warning('Could not load Telegram avatar')
    abort(404)


def add_transaction(cursor, user_id, transaction_type, amount, description="", status="completed"):
    cursor.execute(
        """INSERT INTO transactions (user_id, transaction_type, amount, description, status)
           VALUES (?, ?, ?, ?, ?)""",
        (user_id, transaction_type, amount, description, status),
    )


@bot.message_handler(commands=['start'])
def start_bot(message):
    conn = connect_db()
    c = conn.cursor()
    
    try:
        tg_id = message.chat.id
        username = message.from_user.username
        first_name = message.from_user.first_name or "Пользователь"
        
        if not username:
            bot.send_message(
                tg_id,
                "❌ <b>Ошибка</b>\n\n"
                "У вас не установлен username в Telegram.\n"
                "Пожалуйста, установите username в настройках Telegram и попробуйте снова.",
                parse_mode='HTML'
            )
            return
        
        c.execute("SELECT id, banned, balance, wallet_address, start_count FROM users WHERE username = ?", (username.lower(),))
        user = c.fetchone()
        
        if not user:
            wallet_address = generate_wallet_address()
            balance = 0.0
            start_count = 1
            c.execute("""
                INSERT INTO users (tg_id, username, first_name, balance, wallet_address, start_count)
                VALUES (?, ?, ?, 0.0, ?, 1)
            """, (tg_id, username.lower(), first_name, wallet_address))
            conn.commit()
            print(f"Создан новый пользователь: {first_name} (@{username})")
            
            bot.send_message(
                tg_id,
                f"👋 <b>Добро пожаловать в кошелек!</b>\n\n"
                f"Ваш username: <code>@{username}</code>\n"
                f"💰 Баланс: <b>{balance:.2f} USD</b>\n"
                f"📍 Адрес кошелька:\n<code>{wallet_address}</code>\n\n"
                f"Для входа на сайт:\n"
                f"1. Введите ваш username на сайте\n"
                f"2. Вам будет отправлен код для входа\n\n"
                f"Используйте команду /balance для проверки баланса",
                parse_mode='HTML'
            )
            return
        else:
            user_id, banned, balance, wallet_address, start_count = user
            
            if start_count and start_count >= 11:
                return
            
            new_start_count = (start_count or 0) + 1
            c.execute("UPDATE users SET tg_id = ?, first_name = ?, start_count = ? WHERE id = ?", 
                     (tg_id, first_name, new_start_count, user_id))
            
            if not wallet_address:
                wallet_address = get_or_create_wallet_address(user_id)
            
            conn.commit()
            
            if banned == 1:
                bot.send_message(tg_id, "❌ Вы забанены. Обратитесь к администратору.")
                return
        
        if (start_count or 0) < 11:
            bot.send_message(
                tg_id,
                f"👋 <b>Добро пожаловать в кошелек!</b>\n\n"
                f"Ваш username: <code>@{username}</code>\n"
                f"💰 Баланс: <b>{balance:.2f} USD</b>\n"
                f"📍 Адрес кошелька:\n<code>{wallet_address}</code>\n\n"
                f"Для входа на сайт:\n"
                f"1. Введите ваш username на сайте\n"
                f"2. Вам будет отправлен код для входа\n\n"
                f"Используйте команду /balance для проверки баланса",
                parse_mode='HTML'
            )
    except Exception as e:
        print(f"Ошибка в start_bot: {e}")
        bot.reply_to(message, "Произошла ошибка, попробуйте снова")
    finally:
        conn.close()

@bot.message_handler(commands=['balance'])
def balance_bot(message):
    conn = connect_db()
    c = conn.cursor()
    
    try:
        tg_id = message.chat.id
        username = message.from_user.username
        
        if not username:
            bot.send_message(tg_id, "❌ У вас не установлен username в Telegram.")
            return
        
        c.execute("SELECT balance, banned FROM users WHERE username = ?", (username.lower(),))
        result = c.fetchone()
        
        if not result:
            bot.send_message(tg_id, "Вы не зарегистрированы. Используйте /start")
            return
        
        balance, banned = result
        
        if banned == 1:
            bot.send_message(tg_id, "❌ Вы забанены.")
            return
        
        bot.send_message(
            tg_id,
            f"💰 <b>Ваш баланс:</b> <code>{balance:.2f} USD</code>",
            parse_mode='HTML'
        )
    except Exception as e:
        print(f"Ошибка в balance_bot: {e}")
    finally:
        conn.close()

@bot.message_handler(func=lambda m: m.text and m.text.startswith('/confirm_'))
def confirm_deposit(message):
    if message.chat.id != ADMIN_TG_ID:
        bot.send_message(message.chat.id, "❌ У вас нет прав для этой команды.")
        return
    
    try:
        request_id = int(message.text.split('_')[1])
    except:
        bot.send_message(message.chat.id, "❌ Неверный формат команды.")
        return
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute("SELECT user_id, amount, status FROM deposit_requests WHERE id = ?", (request_id,))
        request_data = c.fetchone()
        
        if not request_data:
            bot.send_message(message.chat.id, "❌ Заявка не найдена.")
            return
        
        user_id, amount, status = request_data
        
        if status != 'pending':
            bot.send_message(message.chat.id, f"❌ Заявка уже обработана (статус: {status}).")
            return
        
        c.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amount, user_id))
        c.execute("UPDATE deposit_requests SET status = 'confirmed' WHERE id = ?", (request_id,))
        add_transaction(c, user_id, 'deposit', amount, f'Пополнение баланса на {amount:.2f} USD')
        conn.commit()
        
        c.execute("SELECT tg_id, balance FROM users WHERE id = ?", (user_id,))
        user_data = c.fetchone()
        
        if user_data and user_data[0]:
            try:
                bot.send_message(
                    user_data[0],
                    f"✅ <b>Пополнение подтверждено!</b>\n\n"
                    f"💰 Сумма: <b>{amount:.2f} USD</b>\n"
                    f"💳 Новый баланс: <b>{user_data[1]:.2f} USD</b>",
                    parse_mode='HTML'
                )
            except Exception as e:
                print(f"Ошибка отправки уведомления пользователю: {e}")
        
        bot.send_message(message.chat.id, f"✅ Заявка #{request_id} подтверждена! Баланс пользователя пополнен на {amount:.2f} USD")
    except Exception as e:
        print(f"Ошибка в confirm_deposit: {e}")
        bot.send_message(message.chat.id, "❌ Произошла ошибка.")
    finally:
        conn.close()

@bot.message_handler(func=lambda m: m.text and m.text.startswith('/reject_'))
def reject_deposit(message):
    if message.chat.id != ADMIN_TG_ID:
        bot.send_message(message.chat.id, "❌ У вас нет прав для этой команды.")
        return
    
    try:
        request_id = int(message.text.split('_')[1])
    except:
        bot.send_message(message.chat.id, "❌ Неверный формат команды.")
        return
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute("SELECT user_id, amount, status FROM deposit_requests WHERE id = ?", (request_id,))
        request_data = c.fetchone()
        
        if not request_data:
            bot.send_message(message.chat.id, "❌ Заявка не найдена.")
            return
        
        user_id, amount, status = request_data
        
        if status != 'pending':
            bot.send_message(message.chat.id, f"❌ Заявка уже обработана (статус: {status}).")
            return
        
        c.execute("UPDATE deposit_requests SET status = 'rejected' WHERE id = ?", (request_id,))
        conn.commit()
        
        c.execute("SELECT tg_id FROM users WHERE id = ?", (user_id,))
        user_data = c.fetchone()
        
        if user_data and user_data[0]:
            try:
                bot.send_message(
                    user_data[0],
                    f"❌ <b>Заявка на пополнение отклонена</b>\n\n"
                    f"💰 Сумма: <b>{amount:.2f} USD</b>\n\n"
                    f"Обратитесь к администратору для уточнения причины.",
                    parse_mode='HTML'
                )
            except Exception as e:
                print(f"Ошибка отправки уведомления пользователю: {e}")
        
        bot.send_message(message.chat.id, f"❌ Заявка #{request_id} отклонена.")
    except Exception as e:
        print(f"Ошибка в reject_deposit: {e}")
        bot.send_message(message.chat.id, "❌ Произошла ошибка.")
    finally:
        conn.close()

@bot.message_handler(commands=['history'])
def history_bot(message):
    conn = connect_db()
    c = conn.cursor()
    
    try:
        tg_id = message.chat.id
        username = message.from_user.username
        
        if not username:
            bot.send_message(tg_id, "❌ У вас не установлен username в Telegram.")
            return
        
        c.execute("SELECT id FROM users WHERE username = ?", (username.lower(),))
        user = c.fetchone()
        
        if not user:
            bot.send_message(tg_id, "Вы не зарегистрированы. Используйте /start")
            return
        
        user_id = user[0]
        c.execute("""
            SELECT transaction_type, amount, description, created_at
            FROM transactions
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 10
        """, (user_id,))
        
        transactions = c.fetchall()
        
        if not transactions:
            bot.send_message(tg_id, "📝 История транзакций пуста")
            return
        
        msg = "📝 <b>Последние транзакции:</b>\n\n"
        for trans in transactions:
            trans_type, amount, desc, created_at = trans
            icon = "➕" if trans_type == "deposit" else "➖" if trans_type == "withdraw" else "💸"
            msg += f"{icon} <b>{trans_type.upper()}</b>: {amount:.2f} USD\n"
            if desc:
                msg += f"   {desc}\n"
            msg += f"   <i>{created_at}</i>\n\n"
        
        bot.send_message(tg_id, msg, parse_mode='HTML')
    except Exception as e:
        print(f"Ошибка в history_bot: {e}")
    finally:
        conn.close()

@app.route('/')
def index():
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if 'user_id' in session:
        return redirect(url_for('home'))
    
    if 'step' not in session or session.get('step') == 'username':
        if request.method == 'POST':
            username = request.form.get('username', '').strip().lower()
            
            if not username:
                return render_template('login.html', step='username', error="Введите username")
            
            if ADMIN_LOGIN_CODE and hmac.compare_digest(username.encode('utf-8'), ADMIN_LOGIN_CODE.encode('ascii')):
                session.clear()
                session['admin'] = True
                return redirect(url_for('admin_panel'))
            
            conn = connect_db()
            c = conn.cursor()
            try:
                c.execute("SELECT tg_id FROM users WHERE username = ?", (username,))
                user = c.fetchone()
                
                if not user:
                    return render_template('login.html', step='username', error="Пользователь не найден")
                
                tg_id = user[0]
                
                code = generate_code()
                c.execute("INSERT INTO login_codes (code, username) VALUES (?, ?)", (code, username))
                conn.commit()
                
                try:
                    bot.send_message(
                        tg_id,
                        f"🔑 <b>Код для входа на сайт:</b>\n\n"
                        f"<code>{code}</code>\n\n"
                        f"Используйте код в течение 15 минут.\n"
                        f"Просто нажмите на код, чтобы скопировать его.",
                        parse_mode='HTML'
                    )
                except Exception as e:
                    print(f"Ошибка отправки сообщения: {e}")
                    return render_template('login.html', step='username', error="Не удалось отправить код. Проверьте, что вы начали диалог с ботом.")
                
                session['username'] = username
                session['step'] = 'code'
                return render_template('login.html', step='code', username=username)
            finally:
                conn.close()
        
        return render_template('login.html', step='username')
    
    elif session.get('step') == 'code':
        if request.method == 'POST':
            code_input = request.form.get('code', '').strip().upper()
            username = session.get('username')
            
            if not code_input:
                return render_template('login.html', step='code', username=username, error="Введите код")
            
            conn = connect_db()
            c = conn.cursor()
            try:
                c.execute('BEGIN IMMEDIATE')
                c.execute("""
                    SELECT username FROM login_codes 
                    WHERE code = ? AND username = ? AND created_at > datetime('now', '-15 minutes')
                """, (code_input, username))
                result = c.fetchone()
                
                if not result:
                    return render_template('login.html', step='code', username=username, error="Неверный или просроченный код")
                
                c.execute("SELECT id, password_hash, balance, banned FROM users WHERE username = ?", (username,))
                user = c.fetchone()
                
                if not user:
                    return render_template('login.html', step='code', username=username, error="Пользователь не найден")
                
                user_id, password_hash, balance, banned = user
                
                if banned == 1:
                    session.clear()
                    return render_template('login.html', step='username', error="Вы забанены. Обратитесь к администратору.")
                
                c.execute("DELETE FROM login_codes WHERE code = ?", (code_input,))
                conn.commit()
                if not password_hash:
                    session['step'] = 'register_password'
                    session['user_id_temp'] = user_id
                    return render_template('login.html', step='register_password', username=username)
                
                session['step'] = 'password'
                session['user_id_temp'] = user_id
                return render_template('login.html', step='password', username=username)
            finally:
                conn.close()
        
        username = session.get('username', '')
        return render_template('login.html', step='code', username=username)
    
    elif session.get('step') == 'register_password':
        if request.method == 'POST':
            password = request.form.get('password', '')
            password_confirm = request.form.get('password_confirm', '')
            username = session.get('username')
            user_id = session.get('user_id_temp')
            
            if not password or len(password) < 4:
                return render_template('login.html', step='register_password', username=username, error="Пароль должен быть не менее 4 символов")
            
            if password != password_confirm:
                return render_template('login.html', step='register_password', username=username, error="Пароли не совпадают")
            
            conn = connect_db()
            c = conn.cursor()
            try:
                password_hash = hash_password(password)
                c.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))
                conn.commit()
                
                c.execute("SELECT balance, banned FROM users WHERE id = ?", (user_id,))
                result = c.fetchone()
                balance, banned = result
                
                session.clear()
                session['user_id'] = user_id
                session['username'] = username
                session['balance'] = balance
                return redirect(url_for('home'))
            finally:
                conn.close()
        
        username = session.get('username', '')
        return render_template('login.html', step='register_password', username=username)
    
    elif session.get('step') == 'password':
        if request.method == 'POST':
            password = request.form.get('password', '')
            username = session.get('username')
            user_id = session.get('user_id_temp')
            
            if not password:
                return render_template('login.html', step='password', username=username, error="Введите пароль")
            
            conn = connect_db()
            c = conn.cursor()
            try:
                c.execute("SELECT password_hash, balance, banned FROM users WHERE id = ?", (user_id,))
                result = c.fetchone()
                
                if not result:
                    session.clear()
                    return redirect(url_for('login'))
                
                stored_hash, balance, banned = result
                
                if hash_password(password) != stored_hash:
                    return render_template('login.html', step='password', username=username, error="Неверный пароль")
                
                if banned == 1:
                    session.clear()
                    return render_template('login.html', step='username', error="Вы забанены. Обратитесь к администратору.")
                
                session.clear()
                session['user_id'] = user_id
                session['username'] = username
                session['balance'] = balance
                return redirect(url_for('home'))
            finally:
                conn.close()
        
        username = session.get('username', '')
        return render_template('login.html', step='password', username=username)
    
    return render_template('login.html', step='username')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/login_direct', methods=['POST'])
def login_direct():
    if 'user_id' in session:
        return redirect(url_for('home'))
    
    data = read_json()
    username = data.get('username', '').strip().lower()
    password = data.get('password', '')
    
    if not username or not password:
        return jsonify({'success': False, 'error': 'Заполните все поля'}), 400
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("SELECT id, password_hash, balance, banned FROM users WHERE username = ?", (username,))
        user = c.fetchone()
        
        if not user:
            return jsonify({'success': False, 'error': 'Пользователь не найден'}), 404
        
        user_id, stored_hash, balance, banned = user
        
        if not stored_hash:
            return jsonify({'success': False, 'error': 'Пароль не установлен. Используйте регистрацию через код'}), 400
        
        if hash_password(password) != stored_hash:
            return jsonify({'success': False, 'error': 'Неверный пароль'}), 401
        
        if banned == 1:
            return jsonify({'success': False, 'error': 'Вы забанены'}), 403
        
        session['user_id'] = user_id
        session['username'] = username
        session['balance'] = balance
        return jsonify({'success': True, 'redirect': url_for('home')})
    except Exception as e:
        print(f"Ошибка в login_direct: {e}")
        return jsonify({'success': False, 'error': 'Ошибка сервера'}), 500
    finally:
        conn.close()

@app.route('/home')
def home():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("SELECT balance, tg_id FROM users WHERE id = ?", (session['user_id'],))
        result = c.fetchone()
        if result is None:
            session.clear()
            return redirect(url_for('login'))
        balance = result[0] or 0.0
        tg_id = result[1]
        session['balance'] = balance
        
        wallet_address = get_or_create_wallet_address(session['user_id'])
        avatar_url = url_for('avatar') if tg_id else None
        
        c.execute("""
            SELECT transaction_type, amount, description, created_at
            FROM transactions
            WHERE user_id = ?
            ORDER BY created_at DESC
            LIMIT 20
        """, (session['user_id'],))
        
        transactions = []
        for row in c.fetchall():
            trans_type, amount, desc, created_at = row
            transactions.append({
                'type': trans_type,
                'amount': amount,
                'description': desc or '',
                'date': created_at
            })
        
        return render_template('home.html',
                             username=session['username'],
                             balance=balance,
                             wallet_address=wallet_address,
                             transactions=transactions,
                             avatar_url=avatar_url)
    except Exception as e:
        print(f"Ошибка в home: {e}")
        return "Ошибка загрузки данных", 500
    finally:
        conn.close()

@app.route('/deposit', methods=['POST'])
def deposit():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    if ADMIN_TG_ID <= 0:
        return jsonify({'success': False, 'error': 'Пополнение временно недоступно'}), 503
    
    data = read_json()
    amount = positive_amount(data.get('amount'))
    
    if amount is None:
        return jsonify({'success': False, 'error': 'Неверная сумма'}), 400
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("SELECT min_deposit, max_deposit FROM settings WHERE id = 1")
        min_dep, max_dep = c.fetchone()
        
        if amount < min_dep or amount > max_dep:
            return jsonify({
                'success': False,
                'error': f'Сумма должна быть от {min_dep:.2f} до {max_dep:.2f} USD'
            }), 400
        
        c.execute("INSERT INTO deposit_requests (user_id, amount) VALUES (?, ?)", 
                  (session['user_id'], amount))
        request_id = c.lastrowid
        conn.commit()
        
        c.execute("SELECT username, tg_id FROM users WHERE id = ?", (session['user_id'],))
        user_data = c.fetchone()
        username = user_data[0] if user_data else 'unknown'
        user_tg_id = user_data[1] if user_data else None
        
        if user_tg_id:
            try:
                bot.send_message(
                    user_tg_id,
                    f"📥 <b>Заявка на пополнение создана!</b>\n\n"
                    f"💰 Сумма: <b>{amount:.2f} USD</b>\n\n"
                    f"📍 Отправьте <b>{amount:.2f}</b> тортов на аккаунт:\n"
                    f"<code>@amaral</code>\n\n"
                    f"⏳ После отправки ожидайте подтверждения администратора.",
                    parse_mode='HTML'
                )
            except Exception as e:
                print(f"Ошибка отправки сообщения пользователю: {e}")
        
        try:
            bot.send_message(
                ADMIN_TG_ID,
                f"📥 <b>Новая заявка на пополнение!</b>\n\n"
                f"👤 Пользователь: @{username}\n"
                f"💰 Сумма: <b>{amount:.2f} USD</b>\n"
                f"🆔 ID заявки: {request_id}\n\n"
                f"Для подтверждения: /confirm_{request_id}\n"
                f"Для отклонения: /reject_{request_id}",
                parse_mode='HTML'
            )
        except Exception as e:
            print(f"Ошибка отправки уведомления админу: {e}")
        
        return jsonify({
            'success': True,
            'message': f'Заявка создана! Отправьте {amount:.2f} тортов на @amaral и ожидайте подтверждения.'
        })
    except Exception as e:
        print(f"Ошибка в deposit: {e}")
        return jsonify({'success': False, 'error': 'Ошибка сервера'}), 500
    finally:
        conn.close()

@app.route('/transfer', methods=['POST'])
def transfer():
    if 'user_id' not in session:
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    data = read_json()
    address_input = data.get('recipient_address')
    recipient_address = address_input.strip() if isinstance(address_input, str) else ''
    amount = positive_amount(data.get('amount'))
    description = data.get('description', '')
    if not isinstance(description, str) or len(description) > 250:
        return jsonify({'success': False, 'error': 'Комментарий должен быть не длиннее 250 символов'}), 400
    
    if not recipient_address:
        return jsonify({'success': False, 'error': 'Введите адрес получателя'}), 400
    
    if amount is None:
        return jsonify({'success': False, 'error': 'Неверная сумма'}), 400
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute("SELECT balance FROM users WHERE id = ?", (session['user_id'],))
        sender = c.fetchone()
        if sender is None:
            return jsonify({'success': False, 'error': 'Пользователь не найден'}), 404
        sender_balance = sender[0] or 0.0
        
        if sender_balance < amount:
            return jsonify({'success': False, 'error': 'Недостаточно средств'}), 400
        
        c.execute("SELECT id, username, tg_id FROM users WHERE wallet_address = ?", (recipient_address,))
        recipient = c.fetchone()
        
        if not recipient:
            return jsonify({'success': False, 'error': 'Адрес получателя не найден'}), 404
        
        recipient_id, recipient_username, recipient_tg_id = recipient
        
        if recipient_id == session['user_id']:
            return jsonify({'success': False, 'error': 'Нельзя переводить самому себе'}), 400
        
        c.execute("SELECT wallet_address FROM users WHERE id = ?", (session['user_id'],))
        sender_address = c.fetchone()[0]
        
        c.execute("UPDATE users SET balance = balance - ? WHERE id = ?", (amount, session['user_id']))
        c.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amount, recipient_id))
        
        desc_sender = f'Перевод пользователю @{recipient_username}: {amount:.2f} USD' + (f' ({description})' if description else '')
        desc_recipient = f'Перевод от @{session["username"]}: {amount:.2f} USD' + (f' ({description})' if description else '')
        
        add_transaction(c, session['user_id'], 'transfer_out', amount, desc_sender)
        add_transaction(c, recipient_id, 'transfer_in', amount, desc_recipient)
        
        conn.commit()
        
        c.execute("SELECT balance FROM users WHERE id = ?", (session['user_id'],))
        new_balance = c.fetchone()[0]
        session['balance'] = new_balance
        
        if recipient_tg_id:
            try:
                bot.send_message(
                    recipient_tg_id,
                    f"💰 <b>Получен перевод!</b>\n\n"
                    f"Сумма: <b>{amount:.2f} USD</b>\n"
                    f"От адреса: <code>{sender_address}</code>\n"
                    f"От пользователя: @{session['username']}\n"
                    f"{f'Комментарий: {escape(description)}' if description else ''}\n\n"
                    f"Ваш новый баланс будет обновлен на сайте.",
                    parse_mode='HTML'
                )
            except Exception as e:
                print(f"Ошибка отправки уведомления получателю: {e}")
        
        return jsonify({
            'success': True,
            'new_balance': new_balance,
            'message': f'✅ Успешно! Вы перевели {amount:.2f} USD на адрес {recipient_address}',
            'recipient_username': recipient_username
        })
    except Exception as e:
        print(f"Ошибка в transfer: {e}")
        return jsonify({'success': False, 'error': 'Ошибка сервера'}), 500
    finally:
        conn.close()

@app.route('/transactions')
def transactions():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("""
            SELECT transaction_type, amount, description, created_at
            FROM transactions
            WHERE user_id = ?
            ORDER BY created_at DESC
        """, (session['user_id'],))
        
        transactions = []
        for row in c.fetchall():
            trans_type, amount, desc, created_at = row
            transactions.append({
                'type': trans_type,
                'amount': amount,
                'description': desc or '',
                'date': created_at
            })
        
        return render_template('transactions.html',
                             username=session['username'],
                             transactions=transactions)
    except Exception as e:
        print(f"Ошибка в transactions: {e}")
        return "Ошибка загрузки данных", 500
    finally:
        conn.close()

@app.route('/admin')
def admin_panel():
    if not session.get('admin'):
        return redirect(url_for('login'))
    return render_template('admin.html')

@app.route('/admin/get_data', methods=['GET'])
def admin_get_data():
    if not session.get('admin'):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("SELECT min_deposit, max_deposit, min_withdraw, max_withdraw FROM settings WHERE id = 1")
        settings = c.fetchone()
        
        c.execute("SELECT tg_id, username, first_name, balance, banned, created_at FROM users")
        users = []
        for row in c.fetchall():
            users.append({
                'tg_id': row[0],
                'username': row[1] or '',
                'first_name': row[2] or '',
                'balance': row[3],
                'banned': row[4],
                'created_at': row[5]
            })
        
        c.execute("""
            SELECT u.tg_id, u.username, t.transaction_type, t.amount, t.description, t.created_at
            FROM transactions t
            JOIN users u ON t.user_id = u.id
            ORDER BY t.created_at DESC
            LIMIT 100
        """)
        
        transactions = []
        for row in c.fetchall():
            transactions.append({
                'tg_id': row[0],
                'username': row[1] or '',
                'type': row[2],
                'amount': row[3],
                'description': row[4] or '',
                'date': row[5]
            })
        
        return jsonify({
            'success': True,
            'settings': {
                'min_deposit': settings[0],
                'max_deposit': settings[1],
                'min_withdraw': settings[2],
                'max_withdraw': settings[3]
            },
            'users': users,
            'transactions': transactions
        })
    except Exception as e:
        print(f"Ошибка в admin_get_data: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        conn.close()

@app.route('/admin/give_balance', methods=['POST'])
def admin_give_balance():
    if not session.get('admin'):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    data = read_json()
    tg_id = data.get('tg_id')
    amount = positive_amount(data.get('amount'))
    
    if amount is None:
        return jsonify({'success': False, 'error': 'Неверная сумма'}), 400
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute('BEGIN IMMEDIATE')
        c.execute("SELECT id FROM users WHERE tg_id = ?", (tg_id,))
        user = c.fetchone()
        
        if not user:
            return jsonify({'success': False, 'error': 'Пользователь не найден'}), 404
        
        user_id = user[0]
        c.execute("UPDATE users SET balance = balance + ? WHERE id = ?", (amount, user_id))
        add_transaction(c, user_id, 'admin_give', amount, f'Выдача администратором: {amount:.2f} USD')
        
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        print(f"Ошибка в admin_give_balance: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        conn.close()

@app.route('/admin/ban_user', methods=['POST'])
def admin_ban_user():
    if not session.get('admin'):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    data = read_json()
    tg_id = data.get('tg_id')
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("UPDATE users SET banned = 1 WHERE tg_id = ?", (tg_id,))
        conn.commit()
        
        try:
            bot.send_message(tg_id, "❌ Вы были забанены администратором.")
        except:
            pass
        
        return jsonify({'success': True})
    except Exception as e:
        print(f"Ошибка в admin_ban_user: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        conn.close()

@app.route('/admin/unban_user', methods=['POST'])
def admin_unban_user():
    if not session.get('admin'):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    data = read_json()
    tg_id = data.get('tg_id')
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("UPDATE users SET banned = 0 WHERE tg_id = ?", (tg_id,))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        print(f"Ошибка в admin_unban_user: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        conn.close()

@app.route('/admin/update_settings', methods=['POST'])
def admin_update_settings():
    if not session.get('admin'):
        return jsonify({'success': False, 'error': 'Unauthorized'}), 401
    
    data = read_json()
    
    conn = connect_db()
    c = conn.cursor()
    
    try:
        c.execute("""
            UPDATE settings SET
                min_deposit = ?,
                max_deposit = ?,
                min_withdraw = ?,
                max_withdraw = ?
            WHERE id = 1
        """, (
            float(data.get('min_deposit', 10)),
            float(data.get('max_deposit', 100000)),
            float(data.get('min_withdraw', 50)),
            float(data.get('max_withdraw', 50000))
        ))
        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        print(f"Ошибка в admin_update_settings: {e}")
        return jsonify({'success': False, 'error': 'Server error'}), 500
    finally:
        conn.close()

def run_bot():
    print("Запуск Telegram бота...")
    while True:
        try:
            bot.infinity_polling(skip_pending=True)
        except Exception as e:
            print(f"Ошибка в боте: {e}")
            try:
                bot.stop_polling()
            except:
                pass
            wait_time = 60 if "409" in str(e) else 20
            print(f"Перезапуск бота через {wait_time} секунд...")
            time.sleep(wait_time)

if __name__ == '__main__':
    print("Инициализация приложения...")
    
    t = threading.Thread(target=run_bot)
    t.daemon = True
    t.start()
    
    print("Запуск веб-сервера на порту 1218")
    app.run(host='0.0.0.0', port=1218, debug=False)
