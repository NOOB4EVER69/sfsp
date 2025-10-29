import os
import uuid
import asyncio
import hashlib
import secrets
from datetime import datetime, timedelta, UTC
from functools import wraps
import json
import subprocess
import io
import threading

from flask import Flask, request, jsonify, redirect, send_from_directory, session, Response
from flask_cors import CORS
from flask_session import Session
import telegram
from telegram.error import TelegramError, InvalidToken, BadRequest, NetworkError, Forbidden
from cryptography.fernet import Fernet

# --- Try to import optional dependencies ---
PILLOW_AVAILABLE = False
OPENCV_AVAILABLE = False
try:
    import cv2
    OPENCV_AVAILABLE = True
except ImportError:
    pass 

# --- CONFIGURATION ---
# Telegram Bot Configuration
BOT_TOKEN = 'BOT_TOKEN_HERE'
CHANNEL_ID = 'CHANNEL_ID_HERE'  # e.g., '@yourchannel' or '-1001234567890'

# Storage mode: 'telegram' or 'local'
STORAGE_MODE = 'telegram'  # Using Telegram storage

# Files for persistent storage (JSON databases)
FILES_DB_FILE = 'files.json'
USERS_DB_FILE = 'users.json'
ENCRYPTION_KEY_FILE = 'encryption.key'
LOCAL_STORAGE_DIR = 'local_storage'

# Max file size: 100MB (in bytes)
MAX_CONTENT_LENGTH = 100 * 1024 * 1024

# --- Encryption Setup ---

def get_encryption_key():
    """Reads or generates the Fernet encryption key."""
    if os.path.exists(ENCRYPTION_KEY_FILE):
        with open(ENCRYPTION_KEY_FILE, 'rb') as f:
            return f.read()
    else:
        key = Fernet.generate_key()
        with open(ENCRYPTION_KEY_FILE, 'wb') as f:
            f.write(key)
        return key

ENCRYPTION_KEY = get_encryption_key()
FERNET = Fernet(ENCRYPTION_KEY)

# --- Database Management ---

def load_db(filename, default_data={}):
    """Loads a JSON database file."""
    if os.path.exists(filename):
        with open(filename, 'r') as f:
            return json.load(f)
    return default_data

def save_db(filename, data):
    """Saves data to a JSON database file."""
    with open(filename, 'w') as f:
        json.dump(data, f, indent=4)

# Load databases
uploaded_files_db = load_db(FILES_DB_FILE, {}) 
users_db = load_db(USERS_DB_FILE, {})

def save_files():
    """Saves the file database."""
    save_db(FILES_DB_FILE, uploaded_files_db)

def save_users():
    """Saves the users database."""
    save_db(USERS_DB_FILE, users_db)

# --- Local Storage Setup ---

def setup_local_storage():
    """Create local storage directory if it doesn't exist."""
    if not os.path.exists(LOCAL_STORAGE_DIR):
        os.makedirs(LOCAL_STORAGE_DIR)
        print(f"✅ Created local storage directory: {LOCAL_STORAGE_DIR}")

def save_file_locally(file_data, file_id):
    """Save file to local storage."""
    setup_local_storage()
    file_path = os.path.join(LOCAL_STORAGE_DIR, f"{file_id}.enc")
    with open(file_path, 'wb') as f:
        f.write(file_data)
    return file_path

def load_file_locally(file_id):
    """Load file from local storage."""
    file_path = os.path.join(LOCAL_STORAGE_DIR, f"{file_id}.enc")
    if os.path.exists(file_path):
        with open(file_path, 'rb') as f:
            return io.BytesIO(f.read())
    return None

def delete_file_locally(file_id):
    """Delete file from local storage."""
    file_path = os.path.join(LOCAL_STORAGE_DIR, f"{file_id}.enc")
    if os.path.exists(file_path):
        os.remove(file_path)
        return True
    return False

# --- Flask App Setup ---

app = Flask(__name__)
CORS(app, supports_credentials=True)

# Session configuration
app.config['SECRET_KEY'] = secrets.token_urlsafe(32)
app.config['SESSION_TYPE'] = 'filesystem'
app.config['SESSION_PERMANENT'] = True
app.config['SESSION_USE_SIGNER'] = True
app.config['SESSION_COOKIE_SECURE'] = False
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=7)
app.config['MAX_CONTENT_LENGTH'] = MAX_CONTENT_LENGTH

Session(app)

# --- Event Loop Management for Async Operations (Windows Fix) ---

class AsyncRunner:
    """Manages async operations with proper event loop handling for Windows."""
    
    def __init__(self):
        self.loop = None
        self._setup_loop()
    
    def _setup_loop(self):
        """Setup the event loop once and reuse it."""
        try:
            # Try to get the current event loop
            self.loop = asyncio.get_event_loop()
        except RuntimeError:
            # If no event loop exists, create a new one
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
        
        # Make sure the loop is running
        if not self.loop.is_running():
            if self.loop.is_closed():
                self.loop = asyncio.new_event_loop()
                asyncio.set_event_loop(self.loop)
    
    def run_async(self, coro):
        """Run async coroutine in the managed event loop."""
        try:
            if self.loop.is_closed():
                self._setup_loop()
            
            # Run the coroutine in the existing loop
            if self.loop.is_running():
                # If loop is already running, we need to run in a thread
                future = asyncio.run_coroutine_threadsafe(coro, self.loop)
                return future.result(timeout=60)
            else:
                # If loop is not running, we can run it directly
                return self.loop.run_until_complete(coro)
                
        except Exception as e:
            print(f"Async operation error: {e}")
            import traceback
            traceback.print_exc()
            return None

# Initialize the async runner
async_runner = AsyncRunner()

def run_async(coro):
    """Convenience function to run async operations."""
    return async_runner.run_async(coro)

# --- Telegram Bot Initialization ---

class TelegramBotManager:
    def __init__(self):
        self.bot = None
        self.is_configured = False
        self.bot_info = None
        self.init_bot()
    
    def init_bot(self):
        """Initialize Telegram bot with comprehensive error handling."""
        try:
            print(f"🔧 Initializing Telegram Bot...")
            
            if not BOT_TOKEN:
                print("❌ BOT_TOKEN is not set")
                return
                
            if not CHANNEL_ID:
                print("❌ CHANNEL_ID is not set")
                return
            
            print(f"   Token: {BOT_TOKEN[:15]}...")
            print(f"   Channel: {CHANNEL_ID}")
            
            # Create bot instance
            self.bot = telegram.Bot(token=BOT_TOKEN)
            
            # Test bot connection
            print("   1. Testing bot connection...")
            self.bot_info = run_async(self.bot.get_me())
            if not self.bot_info:
                print("   ❌ Failed to get bot information")
                return
                
            print(f"   ✅ Bot: @{self.bot_info.username} (ID: {self.bot_info.id})")
            
            # Test channel access - use a simpler approach
            print("   2. Testing channel access...")
            try:
                # Use a simpler test - try to get chat info without complex async
                chat = run_async(self.bot.get_chat(CHANNEL_ID))
                if chat:
                    channel_name = getattr(chat, 'title', 'Unknown')
                    print(f"   ✅ Channel: {channel_name}")
                else:
                    print("   ❌ Cannot access channel")
                    return
            except Exception as e:
                print(f"   ❌ Channel access failed: {e}")
                # Don't return here, let's try the message test
            
            # Test sending a message (this is the real permission test)
            print("   3. Testing permissions...")
            try:
                test_msg = run_async(self.bot.send_message(
                    chat_id=CHANNEL_ID,
                    text="✅ Bot is ready to receive files!",
                    disable_notification=True
                ))
                if test_msg:
                    print(f"   ✅ Permissions OK - Message ID: {test_msg.message_id}")
                    self.is_configured = True
                    print("   🎉 Telegram Bot is fully operational!")
                else:
                    print("   ❌ Failed to send test message")
            except Exception as e:
                print(f"   ❌ Permission test failed: {e}")
                print("   Please make sure the bot is an ADMIN in the channel")
                
        except Exception as e:
            print(f"❌ Telegram initialization error: {e}")
            import traceback
            traceback.print_exc()

# Initialize Telegram Bot Manager
bot_manager = TelegramBotManager()

def is_telegram_configured():
    """Check if Telegram is properly configured."""
    return STORAGE_MODE == 'telegram' and bot_manager.is_configured and bot_manager.bot is not None

# --- Authentication Decorator ---

def login_required(f):
    """Decorator to ensure user is logged in."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({"error": "Unauthorized"}), 401
        return f(*args, **kwargs)
    return decorated_function

def admin_required(f):
    """Decorator to ensure user is admin."""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({"error": "Unauthorized"}), 401
        if not session.get('is_admin', False):
            return jsonify({"error": "Admin access required"}), 403
        return f(*args, **kwargs)
    return decorated_function

# --- Helper Functions ---

def encrypt_data(data):
    """Encrypts bytes data using Fernet."""
    return FERNET.encrypt(data)

def decrypt_data(data):
    """Decrypts bytes data using Fernet."""
    return FERNET.decrypt(data)

async def upload_file_to_telegram(file_stream, filename, file_id):
    """Async function to upload an encrypted file stream to the Telegram channel."""
    if not is_telegram_configured():
        return {"success": False, "error": "Telegram Bot not configured properly."}
    
    try:
        # Reset stream position
        file_stream.seek(0)
        
        print(f"📤 Uploading file to Telegram: {filename} (ID: {file_id})")
        
        # Upload with longer timeouts for large files
        message = await bot_manager.bot.send_document(
            chat_id=CHANNEL_ID, 
            document=file_stream, 
            filename=filename,
            caption=f"🔒 Encrypted File ID: {file_id}",
            read_timeout=60,
            write_timeout=60,
            connect_timeout=30
        )
        
        if message and message.document:
            print(f"✅ File uploaded successfully: {message.document.file_id}")
            return {
                "success": True, 
                "telegram_file_id": message.document.file_id,
                "message_id": message.message_id
            }
        else:
            return {"success": False, "error": "Telegram upload failed to return file_id."}

    except TelegramError as e:
        print(f"Telegram Error during upload: {e}")
        return {"success": False, "error": f"Telegram error: {e}"}
    except Exception as e:
        print(f"Unknown Telegram Error during upload: {e}")
        return {"success": False, "error": f"Upload failed: {e}"}

async def download_file_from_telegram(telegram_file_id):
    """Async function to download an encrypted file from Telegram."""
    if not is_telegram_configured():
        return None, "Telegram Bot not configured properly."

    try:
        print(f"📥 Downloading file from Telegram: {telegram_file_id}")
        file_obj = await bot_manager.bot.get_file(telegram_file_id)
        file_bytes = await file_obj.download_as_bytearray()
        print(f"✅ File downloaded successfully: {len(file_bytes)} bytes")
        return io.BytesIO(file_bytes), None
        
    except TelegramError as e:
        print(f"Telegram Error during download: {e}")
        return None, f"Telegram error: {e}"
    except Exception as e:
        print(f"Unknown Telegram Error during download: {e}")
        return None, f"Download failed: {e}"

def optimize_file(file_data, filename):
    """Placeholder for file optimization logic."""
    return file_data

def get_user_stats(user_id=None):
    """Get statistics for dashboard."""
    files = list(uploaded_files_db.values())
    
    if user_id:
        files = [f for f in files if f.get('uploaded_by_id') == user_id]
    
    total_files = len(files)
    total_size = sum(f.get('file_size', 0) for f in files)
    recent_files = [f for f in files if datetime.fromisoformat(f['upload_date'].replace('Z', '+00:00')) > datetime.now(UTC) - timedelta(days=7)]
    
    return {
        'total_files': total_files,
        'total_size': total_size,
        'recent_files': len(recent_files),
        'files': files[-10:]  # Last 10 files
    }

# --- ROUTES ---

# 1. Authentication Routes

@app.route('/auth_handshake', methods=['POST'])
def auth_handshake():
    """Accepts Firebase UID and establishes Flask session."""
    data = request.get_json()
    uid = data.get('uid')
    username = data.get('username')
    is_admin = data.get('is_admin', False)

    if not uid or not username:
        return jsonify({"error": "Missing UID or username from Firebase"}), 400

    # Store user in local DB if not exists
    if uid not in users_db:
        users_db[uid] = {
            'id': uid,
            'username': username,
            'email': username,
            'is_admin': is_admin,
            'joined_date': datetime.now(UTC).isoformat(),
            'upload_count': 0
        }
        save_users()

    session.permanent = True
    session['user_id'] = uid
    session['username'] = username
    session['is_admin'] = is_admin
    
    return jsonify({"success": True, "user": {"username": username, "is_admin": is_admin}}), 200

@app.route('/logout', methods=['POST'])
def logout():
    """Clears the user session."""
    session.pop('user_id', None)
    session.pop('username', None)
    session.pop('is_admin', None)
    return jsonify({"success": True}), 200

@app.route('/user', methods=['GET'])
def get_user_status():
    """Returns the current user's session status."""
    user_id = session.get('user_id')
    if user_id:
        return jsonify({"success": True, "user": {"username": session['username'], "is_admin": session.get('is_admin', False)}}), 200
    return jsonify({"success": False, "user": None}), 200

# 2. Dashboard Routes

@app.route('/api/dashboard/stats', methods=['GET'])
@login_required
def get_dashboard_stats():
    """Get dashboard statistics for the current user."""
    user_id = session['user_id']
    is_admin = session.get('is_admin', False)
    
    user_stats = get_user_stats(user_id if not is_admin else None)
    
    # Add storage status
    user_stats['storage_mode'] = STORAGE_MODE
    user_stats['telegram_configured'] = is_telegram_configured()
    
    if is_admin:
        # Admin gets additional stats
        total_users = len(users_db)
        user_stats['total_users'] = total_users
        user_stats['admin_stats'] = {
            'total_users': total_users,
            'active_users': len([u for u in users_db.values() if u.get('upload_count', 0) > 0]),
            'total_files_system': len(uploaded_files_db)
        }
    
    return jsonify({"success": True, "stats": user_stats}), 200

@app.route('/api/admin/users', methods=['GET'])
@admin_required
def get_all_users():
    """Get all users (admin only)."""
    users = list(users_db.values())
    # Add file counts for each user
    for user in users:
        user['file_count'] = len([f for f in uploaded_files_db.values() if f.get('uploaded_by_id') == user['id']])
    
    return jsonify({"success": True, "users": users}), 200

# 3. File Management Routes

@app.route('/api/upload', methods=['POST'])
@login_required
def upload_file():
    """Handles file upload with either Telegram or local storage."""
    if 'file' not in request.files:
        return jsonify({"error": "No file part in the request"}), 400

    file = request.files['file']

    if file.filename == '':
        return jsonify({"error": "No selected file"}), 400

    try:
        original_filename = file.filename
        file_data = file.read()
        
        if len(file_data) == 0:
            return jsonify({"error": "File is empty"}), 400
        
        # 1. OPTIMIZE
        optimized_data = optimize_file(file_data, original_filename)
        
        # 2. ENCRYPT
        encrypted_data = encrypt_data(optimized_data)
        file_id = str(uuid.uuid4())
        
        storage_info = {}
        used_telegram = False
        
        if STORAGE_MODE == 'telegram' and is_telegram_configured():
            # 3. UPLOAD TO TELEGRAM
            encrypted_stream = io.BytesIO(encrypted_data)
            upload_result = run_async(upload_file_to_telegram(encrypted_stream, f"{file_id}.enc", file_id))

            if upload_result and upload_result["success"]:
                storage_info = {
                    "storage_type": "telegram",
                    "telegram_file_id": upload_result["telegram_file_id"]
                }
                used_telegram = True
                print(f"✅ Successfully uploaded to Telegram: {original_filename}")
            else:
                error_msg = upload_result.get("error", "Unknown upload error") if upload_result else "No response"
                print(f"❌ Telegram upload failed, falling back to local storage: {error_msg}")
                # Fall back to local storage
                save_file_locally(encrypted_data, file_id)
                storage_info = {
                    "storage_type": "local",
                    "local_file_id": file_id
                }
        else:
            # 3. SAVE TO LOCAL STORAGE
            save_file_locally(encrypted_data, file_id)
            storage_info = {
                "storage_type": "local",
                "local_file_id": file_id
            }
            print(f"ℹ️ Using local storage for: {original_filename}")
        
        # 4. SAVE METADATA
        file_metadata = {
            "id": file_id,
            "original_filename": original_filename,
            "file_size": len(file_data), 
            "encrypted_size": len(encrypted_data),
            "uploaded_by": session['username'],
            "uploaded_by_id": session['user_id'],
            "upload_date": datetime.now(UTC).isoformat(), 
            "mime_type": file.mimetype,
            "flask_download_id": file_id,
            **storage_info
        }
        
        uploaded_files_db[file_id] = file_metadata
        save_files()
        
        # Update user upload count
        if session['user_id'] in users_db:
            users_db[session['user_id']]['upload_count'] = users_db[session['user_id']].get('upload_count', 0) + 1
            save_users()

        response_data = {
            "success": True, 
            "file": file_metadata,
            "used_telegram": used_telegram
        }
        
        return jsonify(response_data), 200

    except Exception as e:
        print(f"Critical Error during upload: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": f"Server processing error: {e}"}), 500

@app.route('/api/files/<file_id>', methods=['DELETE'])
@login_required
def delete_file(file_id):
    """Handles deletion of file metadata and storage."""
    
    file_metadata = uploaded_files_db.get(file_id)
    
    if not file_metadata:
        # Fallback lookup
        for fid, data in uploaded_files_db.items():
            if data.get('id') == file_id:
                file_metadata = data
                file_id = fid
                break

        if not file_metadata:
            return jsonify({"success": False, "message": "File metadata not found"}), 404

    current_user_id = session['user_id']
    is_admin = session.get('is_admin', False)
    
    if file_metadata.get('uploaded_by_id') != current_user_id and not is_admin:
        return jsonify({"success": False, "message": "Permission denied"}), 403

    try:
        # Delete from storage
        if file_metadata.get('storage_type') == 'local':
            delete_file_locally(file_metadata.get('local_file_id', file_id))
        
        # Delete metadata
        del uploaded_files_db[file_id]
        save_files()
        
        # Update user upload count
        if current_user_id in users_db:
            current_count = users_db[current_user_id].get('upload_count', 0)
            users_db[current_user_id]['upload_count'] = max(0, current_count - 1)
            save_users()
        
        return jsonify({"success": True, "message": "File deleted successfully"}), 200
    except Exception as e:
        print(f"Error during file deletion: {e}")
        return jsonify({"success": False, "error": str(e)}), 500

@app.route('/files', methods=['GET'])
@login_required
def list_files():
    """Returns a list of all file metadata for the dashboard."""
    user_id = session['user_id']
    is_admin = session.get('is_admin', False)
    
    if is_admin:
        file_list = list(uploaded_files_db.values())
    else:
        file_list = [f for f in uploaded_files_db.values() if f.get('uploaded_by_id') == user_id]
    
    file_list.sort(key=lambda f: f['upload_date'], reverse=True)
    return jsonify({"success": True, "files": file_list}), 200

@app.route('/download/<file_id>', methods=['GET'])
@login_required
def download_file(file_id):
    """Handles file retrieval from either Telegram or local storage."""
    
    # 1. LOOKUP: File_id is expected to be the UUID key from files.json
    file_metadata = uploaded_files_db.get(file_id)
    
    if not file_metadata:
        # Fallback lookup
        for fid, data in uploaded_files_db.items():
            if data.get('id') == file_id:
                file_metadata = data
                break

        if not file_metadata:
            return jsonify({"error": "File not found"}), 404

    # Check permissions
    current_user_id = session['user_id']
    is_admin = session.get('is_admin', False)
    
    if file_metadata.get('uploaded_by_id') != current_user_id and not is_admin:
        return jsonify({"error": "Permission denied"}), 403

    try:
        encrypted_data = None
        
        if file_metadata.get('storage_type') == 'telegram':
            # Download from Telegram
            telegram_file_id = file_metadata.get('telegram_file_id')
            if not telegram_file_id:
                return jsonify({"error": "File storage information missing"}), 500
            
            encrypted_stream, error = run_async(download_file_from_telegram(telegram_file_id))
            if error or not encrypted_stream:
                return jsonify({"error": f"Telegram download failed: {error}"}), 500
            
            encrypted_data = encrypted_stream.read()
            
        else:
            # Load from local storage
            local_file_id = file_metadata.get('local_file_id', file_id)
            encrypted_stream = load_file_locally(local_file_id)
            if not encrypted_stream:
                return jsonify({"error": "Local file not found"}), 500
            encrypted_data = encrypted_stream.read()
        
        # DECRYPT
        decrypted_data = decrypt_data(encrypted_data)
        
        # SERVE FILE
        return Response(
            decrypted_data,
            mimetype=file_metadata['mime_type'],
            headers={
                "Content-Disposition": f"attachment; filename={file_metadata['original_filename']}",
                "Content-Length": len(decrypted_data)
            }
        )

    except Exception as e:
        print(f"Critical Error during download: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({"error": "Server processing error during download"}), 500

# 4. System Status Route
@app.route('/api/system/status', methods=['GET'])
@login_required
def get_system_status():
    """Get system status information."""
    bot_username = None
    if bot_manager.bot_info:
        bot_username = bot_manager.bot_info.username
            
    status = {
        'storage_mode': STORAGE_MODE,
        'telegram_configured': is_telegram_configured(),
        'total_files': len(uploaded_files_db),
        'total_users': len(users_db),
        'max_file_size': MAX_CONTENT_LENGTH,
        'bot_username': bot_username
    }
    return jsonify({"success": True, "status": status}), 200

# --- Static File Serving & Error Handlers ---
@app.route('/')
def index():
    """Serves the main frontend application."""
    return send_from_directory('.', 'index.html')

@app.route('/<path:path>')
def serve_static(path):
    """Serves other static files, blocking sensitive paths."""
    if path.endswith('.py') or path.startswith('__') or path.endswith(('.json', '.key')):
        return jsonify({"error": "Access denied"}), 403
    return send_from_directory('.', path)

@app.errorhandler(413)
def too_large(e):
    """Custom handler for Flask's file size limit error."""
    return jsonify({"error": "File too large. Maximum size is 100MB."}), 413

@app.errorhandler(500)
def internal_error(e):
    """General 500 internal server error handler."""
    return jsonify({"error": "Internal server error"}), 500

# --- Production Setup ---
if __name__ == '__main__':
    print("🚀 Starting Secure File Sharing Server")
    print(f"🌐 Server URL: http://0.0.0.0:5000")
    print(f"💾 Storage Mode: {STORAGE_MODE}")
    print(f"🖼️  Image compression: {'✅ Available' if PILLOW_AVAILABLE else '❌ Disabled'}")
    print(f"🎬 Video compression: {'✅ Available' if OPENCV_AVAILABLE else '❌ Disabled'}")
    print(f"📁 Loaded {len(uploaded_files_db)} files from persistent storage")
    print(f"👥 Loaded {len(users_db)} users from persistent storage")
    
    # Setup local storage
    setup_local_storage()
    
    # Storage status
    if STORAGE_MODE == 'telegram':
        if is_telegram_configured():
            print("✅ Telegram Bot configured and ready")
            print(f"🤖 Bot: @{bot_manager.bot_info.username}")
        else:
            print("❌ Telegram Bot not configured - uploads will use local storage as fallback")
    else:
        print("✅ Using local storage for file storage")
    
    # Count local files
    local_files = len([f for f in os.listdir(LOCAL_STORAGE_DIR) if f.endswith('.enc')]) if os.path.exists(LOCAL_STORAGE_DIR) else 0
    print(f"📦 Local storage files: {local_files}")

    app.run(host='0.0.0.0', port=5000, debug=False)