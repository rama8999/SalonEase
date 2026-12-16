import os
import re
from datetime import datetime, timedelta
from functools import wraps

from dotenv import load_dotenv
from flask import Flask, request, url_for, jsonify, session, g
from flask_bcrypt import Bcrypt
from flask_cors import CORS
from flask_session import Session
from mysql.connector import connection, errors as mysql_errors
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename
from itsdangerous import BadSignature, SignatureExpired

try:
    import razorpay
except ImportError:          # run: pip install razorpay
    razorpay = None

from cmail import send_mail
from otp import genotp
from stoken import endata, dndata

load_dotenv()

# ---------------------------------------------------------------- CONFIG
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
static_path = os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(static_path, exist_ok=True)
allowed_extensions = {'jpg', 'jpeg', 'png', 'webp', 'gif'}

FRONTEND_URL = os.getenv('FRONTEND_URL', 'http://localhost:5173')
RAZORPAY_KEY_ID = os.getenv('RAZORPAY_KEY_ID', 'rzp_test_U576tXlmdvMcg8').strip()
RAZORPAY_KEY_SECRET = os.getenv('RAZORPAY_KEY_SECRET', '1iqpfZ0UU9y5aWSPfG5OZQLx').strip()
DB_CONFIG = dict(
    user=os.getenv('DB_USER', 'flaskuser'),
    password=os.getenv('DB_PASSWORD', 'admin'),
    host=os.getenv('DB_HOST', 'localhost'),
    database=os.getenv('DB_NAME', 'salondb'),
)

OPEN_TIME = (9, 0)     # salon opens 09:00
CLOSE_TIME = (20, 0)   # salon closes 20:00

SERVICE_CATEGORIES = ['hair', 'skin', 'nails', 'makeup', 'spa', 'bridal']

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.secret_key = os.getenv('SECRET_KEY', 'Code@123')

# React runs on http://localhost:5173 -> allow it to send/receive the session cookie
CORS(app, supports_credentials=True, origins=[FRONTEND_URL])

app.config['SESSION_TYPE'] = 'filesystem'
app.config['SESSION_FILE_DIR'] = os.path.join(BASE_DIR, 'flask_session')
app.config['SESSION_PERMANENT'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
app.config['SESSION_COOKIE_HTTPONLY'] = True   # JS cannot read the cookie
# localhost:5173 -> localhost:5000 is the SAME SITE, so Lax works on http (no HTTPS needed).
# (For a real HTTPS deployment on different domains use SameSite=None + Secure=True)
app.config['SESSION_COOKIE_SAMESITE'] = 'NONE'
app.config['SESSION_COOKIE_SECURE'] = True
app.config['UPLOAD_FOLDER'] = static_path
app.config['MAX_CONTENT_LENGTH'] = 5 * 1024 * 1024  # 5 MB uploads
Session(app)
bcrypt = Bcrypt(app)


# ---------------------------------------------------------------- DB (one connection per request)
def get_db():
    """Safe for Flask's threaded server: every request gets its own MySQL connection."""
    if 'db' not in g:
        g.db = connection.MySQLConnection(**DB_CONFIG)
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop('db', None)
    if db is not None:
        db.close()


# ---------------------------------------------------------------- SMALL HELPERS
def fail(message, code=400):
    return jsonify({"status": "failed", "message": message}), code


def ok(message, code=200, **extra):
    return jsonify({"status": "success", "message": message, **extra}), code


def valid_email(email):
    return bool(re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', email or ''))


def allowed_filetype(filename: str) -> bool:
    return '.' in filename and filename.rsplit('.', 1)[-1].lower() in allowed_extensions


def fmt_time(value):
    """MySQL TIME comes back as timedelta -> 'HH:MM'."""
    if value is None:
        return ''
    secs = int(value.total_seconds())
    return f'{secs // 3600:02d}:{(secs % 3600) // 60:02d}'


def image_url(filename):
    if not filename:
        return None
    return url_for('static', filename=f'uploads/{filename}', _external=True)


def save_image(file_obj):
    """Validate + save an uploaded image. Returns (new_filename, error_response)."""
    if not file_obj or not file_obj.filename:
        return None, None
    if not file_obj.mimetype.startswith('image/'):
        return None, fail('Invalid file, please upload an image')
    if not allowed_filetype(file_obj.filename):
        return None, fail('Invalid filetype, please give jpg, jpeg, png, webp or gif', 422)
    ext = os.path.splitext(secure_filename(file_obj.filename))[1]
    new_filename = genotp() + ext
    file_obj.save(os.path.join(app.config['UPLOAD_FOLDER'], new_filename))
    return new_filename, None


def remove_image(filename):
    if filename:
        try:
            os.remove(os.path.join(app.config['UPLOAD_FOLDER'], filename))
        except OSError:
            pass


def get_razorpay():
    """Returns a Razorpay client, or None when keys are missing (then only 'Pay at Salon' works)."""
    if razorpay is None or not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        return None
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get('adminid'):
            return fail('No session found pls login', 401)
        return f(*args, **kwargs)
    return wrapper


def user_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get('userid'):
            return fail('No session found pls login', 401)
        return f(*args, **kwargs)
    return wrapper


# role -> table / column names (admin & customer tables use different column names, same as ecom037)
ROLES = {
    'admin': dict(table='admindata', id='adminid', name='admin_username', email='admin_useremail',
                  pw='admin_userpassword', addr='admin_useraddress'),
    'user': dict(table='userdata', id='userid', name='username', email='useremail',
                 pw='userpassword', addr='useraddress'),
}


@app.route('/', methods=['GET'])
def home():
    return jsonify({"status": "success", "message": "Salon API is running"}), 200


# ================================================================ AUTH : REGISTER + OTP
def register_account(role):
    cfg = ROLES[role]
    cursor = None
    try:
        data = request.get_json(silent=True)
        if not data:
            return fail('No input data given')
        username = (data.get('username') or '').strip()
        useremail = (data.get('useremail') or '').strip().lower()
        userpassword = (data.get('userpassword') or '').strip()
        useraddress = (data.get('useraddress') or '').strip()
        if not username:
            return fail('Username is required')
        if not useremail:
            return fail('Email required')
        if not valid_email(useremail):
            return fail('Invalid email')
        if len(userpassword) < 6:
            return fail('Password must be at least 6 characters')
        if not useraddress:
            return fail('Address required')
        userphone = (data.get('userphone') or '').strip() or None   # '' would break the UNIQUE column
        usergender = (data.get('usergender') or '').strip().lower() or None
        if usergender not in (None, 'male', 'female', 'other'):
            usergender = None

        hash_password = bcrypt.generate_password_hash(userpassword).decode('utf-8')
        server_otp = genotp()
        otp_expiry_time = datetime.now() + timedelta(minutes=5)

        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute(f"select account_status from {cfg['table']} where {cfg['email']}=%s", [useremail])
        row = cursor.fetchone()
        if row and row[0] == 'active':
            return fail('Account already exists, please login', 409)

        if row:  # registered earlier but never verified -> refresh details + send a new OTP
            if role == 'admin':
                cursor.execute(
                    'update admindata set admin_username=%s,admin_userpassword=%s,admin_useraddress=%s,otp=%s,otp_expiry_time=%s '
                    'where admin_useremail=%s',
                    [username, hash_password, useraddress, server_otp, otp_expiry_time, useremail])
            else:
                cursor.execute(
                    'update userdata set username=%s,userpassword=%s,useraddress=%s,userphone=%s,usergender=%s,otp=%s,otp_expiry_time=%s '
                    'where useremail=%s',
                    [username, hash_password, useraddress, userphone, usergender, server_otp, otp_expiry_time, useremail])
        else:
            if role == 'admin':
                cursor.execute(
                    'insert into admindata(adminid,admin_username,admin_useremail,admin_userpassword,admin_useraddress,otp,otp_expiry_time,account_status) '
                    'values(uuid_to_bin(uuid()),%s,%s,%s,%s,%s,%s,%s)',
                    [username, useremail, hash_password, useraddress, server_otp, otp_expiry_time, 'inactive'])
            else:
                cursor.execute(
                    'insert into userdata(userid,username,useremail,userpassword,useraddress,userphone,usergender,otp,otp_expiry_time,account_status) '
                    'values(uuid_to_bin(uuid()),%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    [username, useremail, hash_password, useraddress, userphone, usergender, server_otp, otp_expiry_time, 'inactive'])
        mydb.commit()

        send_mail(to=useremail, subject=f'Salon {role} registration OTP',
                  body=f'Your OTP is {server_otp}. It is valid for 5 minutes.')
        return ok('Otp has been sent to given mail', useremail=useremail)
    except mysql_errors.IntegrityError:
        get_db().rollback()
        return fail('This phone number is already registered', 409)
    except Exception as e:
        print('Error in register', str(e))
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


def verify_otp(role):
    cfg = ROLES[role]
    cursor = None
    try:
        data = request.get_json(silent=True)
        if not data:
            return fail('No input data was given')
        user_otp = (data.get('otp') or '').strip()
        useremail = (data.get('userEmail') or '').strip().lower()
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute(f"select account_status,otp_expiry_time,otp from {cfg['table']} where {cfg['email']}=%s", [useremail])
        row = cursor.fetchone()
        if not row:
            return fail('No user found', 404)
        status, expiry, stored_otp = row
        if status == 'active':
            return fail('Account already verified, please login', 409)
        if not expiry or expiry < datetime.now():
            return fail('OTP expired, please register again', 401)
        if stored_otp != user_otp:
            return fail('OTP invalid', 400)
        cursor.execute(f"update {cfg['table']} set otp=null,otp_expiry_time=null,account_status='active' where {cfg['email']}=%s", [useremail])
        mydb.commit()
        return ok('otp verification successful')
    except Exception as e:
        get_db().rollback()
        return fail(f'Otp verification failed {str(e)}', 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/create', methods=['POST'])
def admincreate():
    return register_account('admin')


@app.route('/admin/otpverify', methods=['POST'])
def admin_otpverify():
    return verify_otp('admin')


@app.route('/user/create', methods=['POST'])
def usercreate():
    return register_account('user')


@app.route('/user/otpverify', methods=['POST'])
def user_otpverify():
    return verify_otp('user')


# ================================================================ AUTH : LOGIN / SESSION / LOGOUT
def login_account(role):
    cfg = ROLES[role]
    cursor = None
    try:
        data = request.get_json(silent=True)
        if not data:
            return fail('NO input data was given')
        login_email = (data.get('email') or '').strip().lower()
        login_password = data.get('password') or ''
        if not login_email:
            return fail('Email required', 401)
        if not login_password:
            return fail('password required', 401)
        cursor = get_db().cursor(buffered=True)
        cursor.execute(f"select bin_to_uuid({cfg['id']}),account_status,{cfg['pw']},{cfg['name']} from {cfg['table']} where {cfg['email']}=%s", [login_email])
        row = cursor.fetchone()
        if not row:
            return fail('No account found', 400)
        if row[1] != 'active':
            return fail('User Not verified pls register', 403)
        if not bcrypt.check_password_hash(row[2], login_password):
            return fail('Invalid password', 400)

        session.clear()                 # only one role logged in per browser at a time
        session.permanent = True
        if role == 'admin':
            session['adminid'] = row[0]
            session['adminname'] = row[3]
            session['admin_email'] = login_email
            return ok('Login successful', admin={"adminid": row[0], "adminemail": login_email, "adminname": row[3]})
        session['userid'] = row[0]
        session['username'] = row[3]
        session['user_email'] = login_email
        return ok('Login successful', user={"userid": row[0], "useremail": login_email, "username": row[3]})
    except Exception as e:
        print('Error in login', str(e))
        return fail('Login verification failed', 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/login', methods=['POST'])
def adminlogin():
    return login_account('admin')


@app.route('/user/login', methods=['POST'])
def userlogin():
    return login_account('user')


@app.route('/auth/me', methods=['GET'])
def auth_me():
    """Frontend calls this to check if the session cookie is still valid."""
    if session.get('adminid'):
        return ok('admin session active', role='admin', admin={
            "adminid": session['adminid'], "adminemail": session.get('admin_email'), "adminname": session.get('adminname')})
    if session.get('userid'):
        return ok('user session active', role='user', user={
            "userid": session['userid'], "useremail": session.get('user_email'), "username": session.get('username')})
    return fail('No active session', 401)


@app.route('/admin/logout', methods=['GET', 'POST'])
def adminlogout():
    session.clear()
    return ok('admin logout successfull')


@app.route('/user/logout', methods=['GET', 'POST'])
def userlogout():
    session.clear()
    return ok('user logout successfull')


# ================================================================ AUTH : FORGOT / NEW PASSWORD
def forgot_password(role):
    cfg = ROLES[role]
    cursor = None
    try:
        data = request.get_json(silent=True) or {}
        forgot_email = (data.get('email') or '').strip().lower()
        if not forgot_email:
            return fail('email required')
        cursor = get_db().cursor(buffered=True)
        cursor.execute(f"select count(*) from {cfg['table']} where {cfg['email']}=%s", [forgot_email])
        if cursor.fetchone()[0] == 0:
            return fail(f'{role.capitalize()} not registered', 404)
        token = endata({'email': forgot_email, 'role': role})
        reset_link = f'{FRONTEND_URL}/new-password?token={token}'
        send_mail(to=forgot_email, subject=f'Reset link for {role} forgot password',
                  body=f'Click the below link to reset your password (valid 15 minutes):\n{reset_link}')
        return ok('Password reset link sent successfully!')
    except Exception as e:
        print('Forgot password error', str(e))
        return fail('error in forgotpassword', 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/forgotpassword', methods=['POST'])
def user_forgotpassword():
    return forgot_password('user')


@app.route('/admin/forgotpassword', methods=['POST'])
def admin_forgotpassword():
    return forgot_password('admin')


@app.route('/newpassword/<token>', methods=['POST'])
def newpassword(token):
    cursor = None
    try:
        try:
            payload = dndata(token)
        except SignatureExpired:
            return fail('Reset link expired, request a new one', 400)
        except BadSignature:
            return fail('Invalid reset link', 400)
        role, email = payload['role'], payload['email']
        cfg = ROLES[role]
        data = request.get_json(silent=True) or {}
        new_password = (data.get('newpassword') or '').strip()
        if len(new_password) < 6:
            return fail('New password must be at least 6 characters')
        hashed = bcrypt.generate_password_hash(new_password).decode('utf-8')
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute(f"update {cfg['table']} set {cfg['pw']}=%s where {cfg['email']}=%s", [hashed, email])
        mydb.commit()
        return ok('Password reset successfully')
    except Exception as e:
        get_db().rollback()
        print('New password error:', str(e))
        return fail('Error in newpassword', 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ SERVICES  (public read, admin write)
SERVICE_COLS = ('bin_to_uuid(serviceid),service_name,service_description,service_price,'
                'duration_minutes,service_category,service_image,service_status')


def service_dict(r):
    return {"serviceid": r[0], "name": r[1], "description": r[2], "price": float(r[3]),
            "duration": r[4], "category": r[5], "image": image_url(r[6]), "status": r[7]}


@app.route('/services', methods=['GET'])
def public_services():
    cursor = None
    try:
        category = request.args.get('category')
        sql = f"select {SERVICE_COLS} from services where service_status='active'"
        params = []
        if category in SERVICE_CATEGORIES:
            sql += ' and service_category=%s'
            params.append(category)
        sql += ' order by service_category, service_name'
        cursor = get_db().cursor(buffered=True)
        cursor.execute(sql, params)
        return ok('All services', services=[service_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        print('Error in services', str(e))
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/services/<serviceid>', methods=['GET'])
def public_service(serviceid):
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute(f'select {SERVICE_COLS} from services where serviceid=uuid_to_bin(%s)', [serviceid])
        row = cursor.fetchone()
        if not row:
            return fail('No service found', 404)
        return ok('Service', service=service_dict(row))
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/services', methods=['GET'])
@admin_required
def admin_services():
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute(f'select {SERVICE_COLS} from services order by service_category, service_name')
        return ok('Admin services', services=[service_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


def read_service_form():
    """Validate the multipart form used by add + update. Returns (values, error_response)."""
    f = request.form
    name = (f.get('name') or '').strip()
    if not name:
        return None, fail('Service name required')
    try:
        price = float(f.get('price'))
        duration = int(f.get('duration'))
    except (TypeError, ValueError):
        return None, fail('Invalid price or duration', 422)
    if price < 0 or duration <= 0:
        return None, fail('Price must be >= 0 and duration > 0', 422)
    category = f.get('category', 'hair')
    if category not in SERVICE_CATEGORIES:
        return None, fail('Invalid category', 422)
    status = f.get('status', 'active')
    if status not in ('active', 'inactive'):
        status = 'active'
    return dict(name=name, description=(f.get('description') or '').strip(), price=price,
                duration=duration, category=category, status=status), None


@app.route('/admin/addservice', methods=['POST'])
@admin_required
def addservice():
    cursor = None
    new_filename = None
    try:
        values, err = read_service_form()
        if err:
            return err
        new_filename, err = save_image(request.files.get('file'))
        if err:
            return err
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute(
            'insert into services(serviceid,service_name,service_description,service_price,duration_minutes,service_category,service_image,service_status,added_by) '
            'values(uuid_to_bin(uuid()),%s,%s,%s,%s,%s,%s,%s,uuid_to_bin(%s))',
            [values['name'], values['description'], values['price'], values['duration'], values['category'],
             new_filename, values['status'], session.get('adminid')])
        mydb.commit()
        return ok('Service added successfully')
    except Exception as e:
        print('Error in addservice', str(e))
        get_db().rollback()
        remove_image(new_filename)
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/service/update/<serviceid>', methods=['PUT'])
@admin_required
def updateservice(serviceid):
    cursor = None
    new_filename = None
    try:
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select service_image from services where serviceid=uuid_to_bin(%s)', [serviceid])
        row = cursor.fetchone()
        if not row:
            return fail('No service found', 404)
        old_image = row[0]
        values, err = read_service_form()
        if err:
            return err
        new_filename, err = save_image(request.files.get('file'))
        if err:
            return err
        final_image = new_filename or old_image
        cursor.execute(
            'update services set service_name=%s,service_description=%s,service_price=%s,duration_minutes=%s,'
            'service_category=%s,service_status=%s,service_image=%s where serviceid=uuid_to_bin(%s)',
            [values['name'], values['description'], values['price'], values['duration'], values['category'],
             values['status'], final_image, serviceid])
        mydb.commit()
        if new_filename and old_image:
            remove_image(old_image)
        return ok('Service updated successfully')
    except Exception as e:
        print('Error in updateservice', str(e))
        get_db().rollback()
        remove_image(new_filename)
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/service/delete/<serviceid>', methods=['DELETE'])
@admin_required
def deleteservice(serviceid):
    cursor = None
    try:
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select service_image from services where serviceid=uuid_to_bin(%s)', [serviceid])
        row = cursor.fetchone()
        if not row:
            return fail('No service found', 404)
        cursor.execute('delete from services where serviceid=uuid_to_bin(%s)', [serviceid])
        mydb.commit()
        remove_image(row[0])
        return ok('Service deleted successfully')
    except Exception as e:
        get_db().rollback()
        return fail(f'Could not delete service {str(e)}', 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ STAFF  (admin)
@app.route('/admin/staff', methods=['GET'])
@admin_required
def list_staff():
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute('select bin_to_uuid(staffid),staff_name,staff_phone,specialization,staff_status from staff order by staff_name')
        staff = [{"staffid": r[0], "name": r[1], "phone": r[2], "specialization": r[3], "status": r[4]} for r in cursor.fetchall()]
        return ok('Staff', staff=staff)
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/staff', methods=['POST'])
@admin_required
def add_staff():
    cursor = None
    try:
        data = request.get_json(silent=True) or {}
        name = (data.get('name') or '').strip()
        if not name:
            return fail('Staff name required')
        phone = (data.get('phone') or '').strip() or None
        specialization = (data.get('specialization') or '').strip() or None
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('insert into staff(staffid,staff_name,staff_phone,specialization,added_by) values(uuid_to_bin(uuid()),%s,%s,%s,uuid_to_bin(%s))',
                       [name, phone, specialization, session.get('adminid')])
        mydb.commit()
        return ok('Staff added successfully')
    except Exception as e:
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/staff/<staffid>', methods=['PUT'])
@admin_required
def update_staff(staffid):
    cursor = None
    try:
        data = request.get_json(silent=True) or {}
        status = data.get('status')
        if status not in ('available', 'on_leave'):
            return fail('Invalid status')
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('update staff set staff_status=%s where staffid=uuid_to_bin(%s)', [status, staffid])
        mydb.commit()
        return ok('Staff updated')
    except Exception as e:
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/staff/<staffid>', methods=['DELETE'])
@admin_required
def delete_staff(staffid):
    cursor = None
    try:
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('delete from staff where staffid=uuid_to_bin(%s)', [staffid])
        mydb.commit()
        return ok('Staff deleted')
    except Exception as e:
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ CUSTOMERS (admin)
@app.route('/admin/customers', methods=['GET'])
@admin_required
def admin_customers():
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute(
            'select bin_to_uuid(u.userid),u.username,u.useremail,u.userphone,u.useraddress,u.usergender,u.account_status,'
            'count(a.appointmentid) from userdata u left join appointments a on a.userid=u.userid '
            'group by u.userid order by u.username')
        customers = [{"userid": r[0], "name": r[1], "email": r[2], "phone": r[3], "address": r[4],
                      "gender": r[5], "status": r[6], "appointments": r[7]} for r in cursor.fetchall()]
        return ok('Customers', customers=customers)
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ APPOINTMENTS
APPT_SELECT = ('select a.appointmentid,a.service_name,a.price,a.appointment_date,a.appointment_time,a.status,a.payment_status,'
               'a.notes,s.staff_name,bin_to_uuid(a.staffid),bin_to_uuid(a.userid),u.username,u.useremail,u.userphone,a.payment_method '
               'from appointments a join userdata u on u.userid=a.userid left join staff s on s.staffid=a.staffid ')


def appt_dict(r):
    return {"appointmentid": r[0], "service": r[1], "price": float(r[2]), "date": r[3].isoformat(), "time": fmt_time(r[4]),
            "status": r[5], "payment_status": r[6], "notes": r[7], "staff": r[8], "staffid": r[9],
            "userid": r[10], "customer": r[11], "customer_email": r[12], "customer_phone": r[13],
            "payment_method": r[14]}


@app.route('/user/book', methods=['POST'])
@user_required
def book_appointment():
    cursor = None
    try:
        data = request.get_json(silent=True) or {}
        serviceid = data.get('serviceid')
        notes = (data.get('notes') or '').strip()[:255] or None
        try:
            appt_date = datetime.strptime(data.get('appointment_date', ''), '%Y-%m-%d').date()
            appt_time = datetime.strptime(data.get('appointment_time', ''), '%H:%M').time()
        except ValueError:
            return fail('Invalid date or time')
        if not serviceid:
            return fail('Service required')
        start = datetime.combine(appt_date, appt_time)
        if start <= datetime.now():
            return fail('Please choose a future date and time')

        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute("select service_name,service_price,duration_minutes from services where serviceid=uuid_to_bin(%s) and service_status='active'", [serviceid])
        service = cursor.fetchone()
        if not service:
            return fail('Service not available', 404)

        open_dt = datetime.combine(appt_date, appt_time.replace(hour=OPEN_TIME[0], minute=OPEN_TIME[1]))
        close_dt = datetime.combine(appt_date, appt_time.replace(hour=CLOSE_TIME[0], minute=CLOSE_TIME[1]))
        if start < open_dt or start + timedelta(minutes=service[2]) > close_dt:
            return fail(f'Salon timing is {OPEN_TIME[0]:02d}:{OPEN_TIME[1]:02d} to {CLOSE_TIME[0]:02d}:{CLOSE_TIME[1]:02d}. '
                        f'This service takes {service[2]} min, choose an earlier slot')

        cursor.execute("select count(*) from appointments where userid=uuid_to_bin(%s) and appointment_date=%s and appointment_time=%s and status in ('pending','confirmed')",
                       [session['userid'], appt_date, appt_time])
        if cursor.fetchone()[0] > 0:
            return fail('You already have an appointment at this time', 409)

        # salon can serve as many customers at the same time as it has available staff (minimum 1)
        cursor.execute("select count(*) from staff where staff_status='available'")
        capacity = max(1, cursor.fetchone()[0])
        cursor.execute("select count(*) from appointments where appointment_date=%s and appointment_time=%s and status in ('pending','confirmed')",
                       [appt_date, appt_time])
        if cursor.fetchone()[0] >= capacity:
            return fail('This time slot is fully booked, please choose another', 409)

        cursor.execute('insert into appointments(userid,serviceid,service_name,price,appointment_date,appointment_time,notes) '
                       'values(uuid_to_bin(%s),uuid_to_bin(%s),%s,%s,%s,%s,%s)',
                       [session['userid'], serviceid, service[0], service[1], appt_date, appt_time, notes])
        mydb.commit()
        return ok('Appointment booked successfully', 201, appointmentid=cursor.lastrowid)
    except Exception as e:
        print('Error in booking', str(e))
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/appointments', methods=['GET'])
@user_required
def my_appointments():
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute(APPT_SELECT + 'where a.userid=uuid_to_bin(%s) order by a.appointment_date desc, a.appointment_time desc', [session['userid']])
        return ok('My appointments', appointments=[appt_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/appointments/<int:appointmentid>/cancel', methods=['PUT'])
@user_required
def cancel_appointment(appointmentid):
    cursor = None
    try:
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select status,payment_status from appointments where appointmentid=%s and userid=uuid_to_bin(%s)', [appointmentid, session['userid']])
        row = cursor.fetchone()
        if not row:
            return fail('Appointment not found', 404)
        if row[0] not in ('pending', 'confirmed'):
            return fail(f'A {row[0]} appointment cannot be cancelled')
        if row[1] == 'paid':
            return fail('Paid appointments cannot be cancelled online. Please contact the salon for a refund.')
        cursor.execute("update appointments set status='cancelled' where appointmentid=%s", [appointmentid])
        mydb.commit()
        return ok('Appointment cancelled')
    except Exception as e:
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/appointments', methods=['GET'])
@admin_required
def admin_appointments():
    cursor = None
    try:
        where, params = [], []
        status = request.args.get('status')
        date = request.args.get('date')
        if status in ('pending', 'confirmed', 'completed', 'cancelled'):
            where.append('a.status=%s')
            params.append(status)
        if date:
            where.append('a.appointment_date=%s')
            params.append(date)
        sql = APPT_SELECT + ('where ' + ' and '.join(where) + ' ' if where else '') + 'order by a.appointment_date desc, a.appointment_time desc'
        cursor = get_db().cursor(buffered=True)
        cursor.execute(sql, params)
        return ok('Appointments', appointments=[appt_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/admin/appointments/<int:appointmentid>', methods=['PUT'])
@admin_required
def admin_update_appointment(appointmentid):
    """Admin can change status, assign staff and mark payment (send only the fields to change)."""
    cursor = None
    try:
        data = request.get_json(silent=True) or {}
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select status,appointment_date,appointment_time,payment_method from appointments where appointmentid=%s', [appointmentid])
        row = cursor.fetchone()
        if not row:
            return fail('Appointment not found', 404)
        current_status, appt_date, appt_time, current_method = row

        sets, params = [], []
        if 'status' in data:
            if data['status'] not in ('pending', 'confirmed', 'completed', 'cancelled'):
                return fail('Invalid status')
            sets.append('status=%s')
            params.append(data['status'])
        if 'staffid' in data:
            if data['staffid']:
                cursor.execute("select count(*) from appointments where staffid=uuid_to_bin(%s) and appointment_date=%s and appointment_time=%s "
                               "and status in ('pending','confirmed') and appointmentid<>%s",
                               [data['staffid'], appt_date, appt_time, appointmentid])
                if cursor.fetchone()[0] > 0:
                    return fail('This staff member already has an appointment at that time', 409)
                sets.append('staffid=uuid_to_bin(%s)')
                params.append(data['staffid'])
            else:
                sets.append('staffid=null')
        if 'payment_status' in data:
            if data['payment_status'] not in ('unpaid', 'paid'):
                return fail('Invalid payment status')
            if data['payment_status'] == 'paid' and current_status == 'cancelled' and data.get('status') != 'completed':
                return fail('Cancelled appointment cannot be paid')
            if data['payment_status'] == 'paid':
                sets.append("payment_status='paid', payment_method=coalesce(payment_method,'cash'), paid_at=coalesce(paid_at,now())")
            else:
                if current_method == 'online':
                    return fail('Online (Razorpay) payments cannot be reverted to unpaid')
                sets.append("payment_status='unpaid', payment_method=null, paid_at=null")
        if not sets:
            return fail('Nothing to update')
        cursor.execute(f"update appointments set {', '.join(sets)} where appointmentid=%s", params + [appointmentid])
        mydb.commit()
        return ok('Appointment updated')
    except Exception as e:
        get_db().rollback()
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ PAYMENT (Razorpay online / pay at salon)
@app.route('/user/appointments/<int:appointmentid>', methods=['GET'])
@user_required
def my_appointment(appointmentid):
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)
        cursor.execute(APPT_SELECT + 'where a.appointmentid=%s and a.userid=uuid_to_bin(%s)', [appointmentid, session['userid']])
        row = cursor.fetchone()
        if not row:
            return fail('Appointment not found', 404)
        return ok('Appointment', appointment=appt_dict(row), online_payment=get_razorpay() is not None)
    except Exception as e:
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/payment/create', methods=['POST'])
@user_required
def payment_create():
    """Step 1: create a Razorpay order. The amount comes from the DATABASE, never from the browser."""
    cursor = None
    try:
        client = get_razorpay()
        if client is None:
            return fail('Online payment is not configured. Please choose Pay at Salon.', 503)
        data = request.get_json(silent=True) or {}
        try:
            appointmentid = int(data.get('appointmentid'))
        except (TypeError, ValueError):
            return fail('Appointment required')
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select price,status,payment_status from appointments where appointmentid=%s and userid=uuid_to_bin(%s)',
                       [appointmentid, session['userid']])
        row = cursor.fetchone()
        if not row:
            return fail('Appointment not found', 404)
        if row[2] == 'paid':
            return fail('This appointment is already paid', 409)
        if row[1] not in ('pending', 'confirmed'):
            return fail(f'Cannot pay for a {row[1]} appointment')
        amount = int(round(float(row[0]) * 100))          # rupees -> paise
        if amount < 100:
            return fail('Amount is too small for online payment (minimum Rs 1)')
        order = client.order.create({"amount": amount, "currency": "INR", "receipt": f"appt_{appointmentid}",
                                     "notes": {"appointmentid": str(appointmentid)}})
        cursor.execute('update appointments set razorpay_orderid=%s where appointmentid=%s', [order['id'], appointmentid])
        mydb.commit()
        return ok('Order created', order={"order_id": order['id'], "amount": order['amount'], "currency": order['currency']},
                  razorpay_key=RAZORPAY_KEY_ID)
    except Exception as e:
        get_db().rollback()
        print('Error in payment create', str(e))
        return fail(f'Could not start payment: {str(e)}', 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/payment/verify', methods=['POST'])
@user_required
def payment_verify():
    """Step 2: after Razorpay checkout, verify the signature and mark the appointment paid."""
    cursor = None
    try:
        client = get_razorpay()
        if client is None:
            return fail('Online payment is not configured', 503)
        data = request.get_json(silent=True) or {}
        order_id = data.get('razorpay_order_id')
        payment_id = data.get('razorpay_payment_id')
        signature = data.get('razorpay_signature')
        try:
            appointmentid = int(data.get('appointmentid'))
        except (TypeError, ValueError):
            return fail('Appointment required')
        if not (order_id and payment_id and signature):
            return fail('Payment details missing')
        mydb = get_db()
        cursor = mydb.cursor(buffered=True)
        cursor.execute('select razorpay_orderid,payment_status from appointments where appointmentid=%s and userid=uuid_to_bin(%s)',
                       [appointmentid, session['userid']])
        row = cursor.fetchone()
        if not row:
            return fail('Appointment not found', 404)
        if row[1] == 'paid':
            return ok('Already paid')
        if not row[0] or row[0] != order_id:
            return fail('Order does not match this appointment')
        try:
            client.utility.verify_payment_signature({"razorpay_order_id": order_id, "razorpay_payment_id": payment_id,
                                                     "razorpay_signature": signature})
        except razorpay.errors.SignatureVerificationError:
            print('Signature verification failed')
            return fail('Payment verification failed', 400)
        cursor.execute("update appointments set payment_status='paid',payment_method='online',razorpay_paymentid=%s,paid_at=now() "
                       'where appointmentid=%s', [payment_id, appointmentid])
        mydb.commit()
        return ok('Payment successful', payment={"payment_id": payment_id, "order_id": order_id})
    except Exception as e:
        get_db().rollback()
        print('Error in payment verify', str(e))
        return fail(f'Payment verification error: {str(e)}', 500)
    finally:
        if cursor:
            cursor.close()


# ================================================================ DASHBOARDS
@app.route('/admin/dashboard', methods=['GET'])
@admin_required
def admin_dashboard():
    cursor = None
    try:
        cursor = get_db().cursor(buffered=True)

        def one(sql):
            cursor.execute(sql)
            return cursor.fetchone()[0]

        stats = {
            "services": one("select count(*) from services where service_status='active'"),
            "staff": one('select count(*) from staff'),
            "customers": one("select count(*) from userdata where account_status='active'"),
            "appointments": one('select count(*) from appointments'),
            "pending": one("select count(*) from appointments where status='pending'"),
            "today": one("select count(*) from appointments where appointment_date=curdate() and status in ('pending','confirmed')"),
            "revenue": float(one("select coalesce(sum(price),0) from appointments where payment_status='paid'")),
        }
        cursor.execute(APPT_SELECT + 'order by a.created_at desc limit 5')
        return ok('Admin dashboard', stats=stats, recent=[appt_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        print('Error in admin dashboard', str(e))
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


@app.route('/user/dashboard', methods=['GET'])
@user_required
def user_dashboard():
    cursor = None
    try:
        uid = session['userid']
        cursor = get_db().cursor(buffered=True)

        def one(sql):
            cursor.execute(sql, [uid])
            return cursor.fetchone()[0]

        stats = {
            "upcoming": one("select count(*) from appointments where userid=uuid_to_bin(%s) and status in ('pending','confirmed') and appointment_date>=curdate()"),
            "completed": one("select count(*) from appointments where userid=uuid_to_bin(%s) and status='completed'"),
            "total": one('select count(*) from appointments where userid=uuid_to_bin(%s)'),
            "spent": float(one("select coalesce(sum(price),0) from appointments where userid=uuid_to_bin(%s) and payment_status='paid'")),
        }
        cursor.execute(APPT_SELECT + "where a.userid=uuid_to_bin(%s) and a.status in ('pending','confirmed') and a.appointment_date>=curdate() "
                       'order by a.appointment_date, a.appointment_time limit 5', [uid])
        return ok('User dashboard', stats=stats, upcoming=[appt_dict(r) for r in cursor.fetchall()])
    except Exception as e:
        print('Error in user dashboard', str(e))
        return fail(str(e), 500)
    finally:
        if cursor:
            cursor.close()


if __name__ == '__main__':
    app.run(port=5000, debug=True)
