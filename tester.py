import datetime
from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, session
import mariadb
import json
from contextlib import closing
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.middleware.proxy_fix import ProxyFix
from flask_sqlalchemy import SQLAlchemy
from dotenv import load_dotenv
import os
from urllib.parse import quote_plus
from flask_login import LoginManager, UserMixin, login_required, login_user, current_user, logout_user
from wtforms import StringField, SubmitField, TextAreaField, BooleanField, PasswordField
from wtforms.validators import DataRequired
from flask_wtf import FlaskForm
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import pymemcache
from flask_caching import Cache
from db_manager import DataBaseManager
from datetime import datetime, timedelta
from waitress import serve
from analytics import (DOWNTIME_REASONS, FALSE_TICKET_SQL, LIFT_DEFAULT_PERIOD, LIFT_PERIODS, MONTHS, NOISE_TICKET_SQL,
                       build_analytics,
                       build_attention, build_city, build_lift, build_mechanics, status_period, choose_period, complete_months, lift_months, repair_text, ticket_view)
from yearly_stats_cache import yearly_cache  # Кэширование годовой статистики

UPLOAD_FOLDER = 'static'
load_dotenv()

db_table_name = os.getenv("DB_NAME_SITE")
db_password = os.getenv("DB_PASSWORD")
db_user = os.getenv("DB_USER")
db_port = os.getenv("DB_PORT")
db_host = os.getenv("DB_HOST")

pc_host = os.getenv("HOST")
db_table = os.getenv("DB_TABLE", "zayavki")

tester = Flask(__name__, static_folder='static')
# Сайт работает за nginx: берём реальный IP клиента и схему из X-Forwarded-*
tester.wsgi_app = ProxyFix(tester.wsgi_app, x_for=1, x_proto=1, x_host=1)
tester.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
tester.config['SQLALCHEMY_DATABASE_URI'] = (
    f'mariadb+pymysql://{quote_plus(db_user)}:{quote_plus(db_password)}@{db_host}:{db_port}/{db_table_name}'
)
tester.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 3600,
    'pool_size': 15,
    'max_overflow': 5
}

client = pymemcache.Client('localhost')

login_manager = LoginManager(tester)
login_manager.login_view = 'login'
login_manager.login_message = 'Войдите, чтобы открыть эту страницу'
login_manager.login_message_category = 'info'

tester.config['SECRET_KEY'] = os.getenv('SECRET_KEY')
tester.config['SESSION_COOKIE_HTTPONLY'] = True
tester.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
tester.config['PERMANENT_SESSION_LIFETIME'] = 12 * 3600  # 12 часов без активности
tester.config['REMEMBER_COOKIE_DURATION'] = 7 * 24 * 3600  # 7 дней
use_https = os.getenv('HTTPS', 'false').lower() == 'true'
tester.config['SESSION_COOKIE_SECURE'] = use_https
tester.config['REMEMBER_COOKIE_SECURE'] = use_https
tester.config['REMEMBER_COOKIE_HTTPONLY'] = True
db = SQLAlchemy(tester)

# Ограничение попыток входа (защита от подбора пароля)
limiter = Limiter(get_remote_address, app=tester, storage_uri="memory://")
cache = Cache(tester, config={'CACHE_TYPE': 'simple'})

# Хэш-заглушка, чтобы время ответа не выдавало существование логина
DUMMY_PASSWORD_HASH = generate_password_hash(os.urandom(16).hex())


@login_manager.user_loader
def load_user(user_id):
    try:
        return db.session.get(Users, int(user_id))
    except Exception:
        db.session.rollback()
        try:
            return db.session.get(Users, int(user_id))
        except Exception:
            return None


class LoginForm(FlaskForm):
    username = StringField('Логин', validators=[DataRequired()])
    password = PasswordField('Пароль', validators=[DataRequired()])
    submit = SubmitField('Войти')


@tester.route('/', methods=['GET', 'POST'])
@tester.route('/login', methods=['GET', 'POST'])
@limiter.limit("5 per minute; 20 per hour", methods=["POST"])
def login():
    form = LoginForm()
    if form.validate_on_submit():
        user = Users.query.filter_by(username=form.username.data).first()
        # Хэш проверяется всегда, даже если пользователя нет
        password_hash = user.password if user else DUMMY_PASSWORD_HASH
        if check_password_hash(password_hash, form.password.data) and user:
            session.clear()
            login_user(user, remember=False)
            session.permanent = True
            session['access'] = user.access
            return redirect(url_for('base'))
        flash("Неверный логин или пароль. Проверьте раскладку клавиатуры и Caps Lock.", "error")

    return render_template('login.html', form=form)


@tester.errorhandler(429)
def too_many_requests(e):
    flash("Слишком много попыток входа. Подождите несколько минут и попробуйте снова.", "warning")
    return render_template('login.html', form=LoginForm()), 429


class Users(db.Model, UserMixin):
    __tablename__ = 'users'
    id = db.Column(db.Integer(), primary_key=True)
    username = db.Column(db.String(50), nullable=False, unique=True)
    password = db.Column(db.String(162), nullable=False)
    access = db.Column(db.Integer, nullable=False)


@tester.route('/logout/')
@login_required
def logout():
    logout_user()
    session.clear()
    flash("Вы вышли из системы.", "info")
    return redirect(url_for('login'))


@tester.route('/base', methods=['GET', 'POST'])
@login_required
def base():
    if request.method == 'GET':
        image_value = request.args.get('image_value')
        city = request.args.get('city')
        session['table_name'] = db_table
        session['config_file'] = "vostok"
        table_name = db_table
        current_month_index = int((datetime.now(tz=None)).strftime("%m")) - 1
        current_year_index = int((datetime.now(tz=None)).strftime("%Y"))
        db_manager = DataBaseManager()
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()
            cursor.execute(f'''SELECT g.Город FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                GROUP BY Город
                                UNION
                                SELECT g.Город FROM lifts l
                                JOIN doma d ON l.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE d.is_active = 1
                                GROUP BY g.Город
                                ORDER BY Город''')
            data8 = cursor.fetchall()
            cities = [city[-1] for city in data8]
            # ГОДЫ ДЛЯ ФИЛЬТРА
            cursor.execute(f'''SELECT DISTINCT YEAR(FROM_UNIXTIME(Дата_заявки)) FROM {table_name}
                                WHERE NOT pc_id IS NULL''')
            years = sorted({row[0] for row in cursor.fetchall() if row[0]} | {current_year_index}, reverse=True)
            # ФИЛЬТРЫ ИЗ АДРЕСА: неизвестные значения заменяем значениями по умолчанию
            town = city if city in cities else None
            selected_month = request.args.get('month', type=int)
            if selected_month not in range(1, 13):
                selected_month = current_month_index + 1
            selected_year = request.args.get('year', type=int)
            if selected_year not in years:
                selected_year = current_year_index
            # КОЛ-ВО ЛИФТОВ ВЫБРАННОГО ГОРОДА
            if town:
                cursor.execute('''SELECT count(z.id)
                                FROM lifts z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Город = ?
                                AND d.is_active = 1''', (town,))
            else:
                cursor.execute((f'''SELECT count(z.id)
                                FROM lifts z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE d.is_active = 1'''))
            data1 = cursor.fetchall()
            # ЗАСТРЕВАНИЯ В МЕСЯЦ ГОРОДА
            if town:
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND Причина = ?
                                AND Город = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           ('Застревание', town, f'{str(selected_month).zfill(2)}', str(selected_year),))
            else:
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND Причина = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           ('Застревание', f'{str(selected_month).zfill(2)}', str(selected_year),))
            data3 = cursor.fetchall()
            # НЕИСПРАВНОСТИ ЗА МЕСЯЦ ГОРОДА
            if town:
                cursor.execute(f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Город = ?
                                AND NOT LOWER(Комментарий) LIKE '%электр%'
                                AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                AND NOT LOWER(Комментарий) LIKE '%пож%'
                                AND Причина in (?, ?)
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL''',
                           (town, 'Неисправность', 'Остановлен', str(selected_month).zfill(2), str(selected_year)))
            else:
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE NOT LOWER(Комментарий) LIKE '%электр%'
                                AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                AND NOT LOWER(Комментарий) LIKE '%пож%'
                                AND Причина in (?, ?)
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           ('Неисправность', 'Остановлен', f'{str(selected_month).zfill(2)}', str(selected_year),))
            data4 = cursor.fetchall()
            # ОСТАНОВЛЕННЫЕ ЗА МЕСЯЦ
            if town:
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Причина = ?
                                AND z.дата_запуска IS Null
                                AND Город = ?
                                AND NOT (LOWER(Комментарий) LIKE '%ложн%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           ('Остановлен', town, f'{str(selected_month).zfill(2)}', str(selected_year),))
            else:
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Причина = ?
                                AND z.дата_запуска IS Null
                                AND NOT (LOWER(Комментарий) LIKE '%ложн%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           ('Остановлен', f'{str(selected_month).zfill(2)}', str(selected_year),))
            data5 = cursor.fetchall()
            # ЛИНЕЙНЫЕ В МЕСЯЦ ГОРОДА
            if town:
                cursor.execute(f'''SELECT COUNT(z.Причина)
                                FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE z.Причина = ?
                                AND z.Дата_запуска IS NULL
                                AND g.Город = ?
                                AND NOT pc_id IS NULL''', ('Линейная', town))
            else:
                cursor.execute(f'''SELECT COUNT(z.Причина)
                                FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE z.Причина = ?
                                AND z.Дата_запуска IS NULL
                                AND NOT pc_id IS NULL''', ('Линейная',))
            data6 = cursor.fetchall()
            # ТЕКУЩИЕ ЗАЯВКИ
            if town:
                cursor.execute((f'''SELECT count(*) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Дата_запуска IS NULL
                                AND NOT Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК')
                                AND Город = ?
                                AND NOT pc_id IS NULL'''),(town,))
            else:
                cursor.execute(f'''SELECT count(*) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Дата_запуска IS NULL
                                AND NOT Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК')
                                AND NOT pc_id IS NULL''')
            data14 = cursor.fetchall()
            # ЗАЯВКИ УК
            if town:
                cursor.execute((f'''SELECT count(*) FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            WHERE Дата_запуска IS NULL
                                            AND Причина = ?
                                            AND Город = ?
                                            AND NOT pc_id IS NULL'''),('УК', town,))
            else:
                cursor.execute((f'''SELECT count(*) FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            WHERE Дата_запуска IS NULL
                                            AND Причина = ?
                                            AND NOT pc_id IS NULL'''),('УК',))
            data15 = cursor.fetchall()
            # ЛОЖНЫЕ ТЕКУЩЕГО МЕСЯЦА
            if town:
                cursor.execute(f'''SELECT count(Комментарий) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Город = ?
                                AND (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL''',
                           (town, str(selected_month).zfill(2), str(selected_year)))
            else:
                cursor.execute((f'''SELECT count(Комментарий) FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                AND NOT pc_id IS NULL'''),
                           (f'{str(selected_month).zfill(2)}', str(selected_year),))
            data7 = cursor.fetchall()

            if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                procent1 = '%.1f' % ((data3[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
            else:
                procent1 = '0'
            if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                procent2 = '%.1f' % ((data4[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
            else:
                procent2 = '0'
            if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                procent3 = '%.1f' % ((data7[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
            else:
                procent3 = '0'
            # ГРАФИК ОБРАЩЕНИЙ ЛИНЕЙНЫЙ
            if town:
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Город = ?
                                AND EXTRACT(YEAR FROM FROM_UNIXTIME(Дата_заявки)) = ?
                                AND NOT pc_id IS NULL;''', (town, selected_year))
            else:
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE EXTRACT(YEAR FROM FROM_UNIXTIME(Дата_заявки)) = ?
                                AND NOT pc_id IS NULL;''', (selected_year,))
            data9 = cursor.fetchall()
            # ГРАФИК ЗАСТРЕВАНИЙ СТОЛБЧАТЫЙ
            if town:
                cursor.execute((f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Город = ?
                                AND Причина = ?
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%'
                                OR LOWER(Комментарий) LIKE '%на момент%')
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                AND NOT pc_id IS NULL;'''), (town, 'Застревание', selected_year))
            else:
                cursor.execute((f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z 
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Причина = ?
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%'
                                OR LOWER(Комментарий) LIKE '%на момент%')
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ? 
                                AND NOT pc_id IS NULL;'''),('Застревание', selected_year))
            data10 = cursor.fetchall()
            # ГРАФИК НЕИСПРАВНОСТЕЙ СТОЛБЧАТЫЙ
            if town:
                cursor.execute(f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Город = ?
                                AND Причина IN ('Неисправность', 'Остановлен')
                                AND NOT LOWER(Комментарий) LIKE '%электр%'
                                AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                AND NOT LOWER(Комментарий) LIKE '%пож%'
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                AND NOT pc_id IS NULL;''', (town, selected_year))
            else:
                cursor.execute(f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z 
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Причина IN ('Неисправность', 'Остановлен')
                                AND NOT LOWER(Комментарий) LIKE '%электр%'
                                AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                AND NOT LOWER(Комментарий) LIKE '%пож%'
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ? 
                                AND NOT pc_id IS NULL;''', (selected_year,))
            data12 = cursor.fetchall()

            # ГРАФИК ЛОЖНЫХ СТОЛБЧАТЫЙ
            if town:
                cursor.execute(f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE Город = ?
                                AND (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                AND NOT pc_id IS NULL;''', (town, selected_year))
            else:
                cursor.execute(f'''SELECT 
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                FROM {table_name} z 
                                JOIN goroda g ON z.id_город = g.id
                                WHERE (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ? 
                                AND NOT pc_id IS NULL;''', (selected_year,))
            data13 = cursor.fetchall()
            if town:
                cursor.execute(f'''SELECT
                                    COUNT(CASE
                                                WHEN MONTH(FROM_UNIXTIME(z.Дата_заявки)) = ?
                                                 AND YEAR(FROM_UNIXTIME(z.Дата_заявки)) = ?
                                                THEN 1 END) AS vsego,
                                    COUNT(CASE WHEN Причина = 'Остановлен' AND z.дата_запуска IS Null THEN 1 END) AS stopped,
                                    COUNT(CASE WHEN Причина = 'Линейная' AND z.Дата_запуска IS Null THEN 1 END) AS lineynaya,
                                    COUNT(CASE WHEN Причина = 'Связь' AND z.Дата_запуска IS Null THEN 1 END) AS svyaz
                                    FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Город = ?
                                    AND NOT pc_id IS NULL''', (selected_month, selected_year, town))
                query = cursor.fetchall()
            else:
                cursor.execute((f'''SELECT 
                                    COUNT(CASE
                                                WHEN MONTH(FROM_UNIXTIME(z.Дата_заявки)) = ?
                                                 AND YEAR(FROM_UNIXTIME(z.Дата_заявки)) = ?
                                                THEN 1 END) AS vsego,
                                    COUNT(CASE WHEN Причина = 'Остановлен' AND z.дата_запуска IS Null THEN 1 END) AS stopped,
                                    COUNT(CASE WHEN Причина = 'Линейная' AND z.Дата_запуска IS Null THEN 1 END) AS lineynaya,
                                    COUNT(CASE WHEN Причина = 'Связь' AND z.Дата_запуска IS Null THEN 1 END) AS svyaz,
                                    COUNT(CASE WHEN Причина = 'УК' AND z.Дата_запуска IS Null THEN 1 END) AS uk
                                    FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE NOT pc_id IS NULL'''), (selected_month, selected_year))
                query = cursor.fetchall()
        return render_template(f'vostok.html',
                               data1=data1,
                               data2=query,
                               data3=data3,
                               data4=data4,
                               data5=data5,
                               data6=data6,
                               data7=data7,
                               data8=cities,
                               years=years,
                               selected_year=selected_year,
                               selected_month=selected_month,
                               default_year=current_year_index,
                               default_month=current_month_index + 1,
                               town=town,
                               data9=data9[0],
                               data10=data10,
                               data12=data12,
                               data13=data13,
                               data14=data14,
                               data15=data15,
                               procent1=procent1,
                               procent2=procent2,
                               procent3=procent3)
    elif request.method == 'POST':
        data = request.get_json()
        table_name = session.get('table_name')
        db_manager = DataBaseManager()
        selected_city = data.get('selectedCity')
        month_list = data.get('monthList')
        if selected_city == "all" or selected_city is None:
            town = None
        else:
            town = selected_city
        current_month_index = int((datetime.now(tz=None)).strftime("%m")) - 1
        current_year = int((datetime.now(tz=None)).strftime("%Y"))
        try:
            selected_year = int(data.get('year'))
        except (TypeError, ValueError):
            selected_year = current_year
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()
            # ВЫБОР ГОРОДА
            # ЭТО ЕСЛИ ВЫБРАЛИ НА САЙТЕ "ВСЕ ГОРОДА"
            if selected_city == 'all':
                # ВСЕГО ЗАЯВОК, ОСТАНОВКИ, ЛИНЕЙНЫЕ
                cursor.execute(
                    f'''
                    SELECT
                        COUNT(CASE 
                            WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = ?
                             AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                            THEN 1 END) AS vsego,
                        COUNT(CASE 
                            WHEN Причина = 'Остановлен'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS stopped,
                        COUNT(CASE 
                            WHEN Причина = 'Линейная'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS lineynaya,
                        COUNT(CASE 
                            WHEN Причина = 'Связь'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS svyaz
                    FROM {table_name} z
                    JOIN goroda g ON z.id_город = g.id
                    WHERE pc_id IS NOT NULL
                    ''', (month_list, selected_year))

                query = cursor.fetchall()

                # КОЛ-ВО ЛИФТОВ ВЫБРАННОГО ГОРОДА
                cursor.execute(f'''SELECT count(z.id)
                                    FROM lifts z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE d.is_active = 1''')
                data1 = cursor.fetchall()
                # ТЕКУЩИЕ ЗАЯВКИ
                cursor.execute(f'''SELECT count(*) FROM {table_name} z
                                    WHERE Дата_запуска IS NULL 
                                    AND not Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК') 
                                    AND NOT pc_id IS NULL''')
                data14 = cursor.fetchall()
                # ГОДОВАЯ СТАТИСТИКА
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE EXTRACT(YEAR FROM FROM_UNIXTIME(Дата_заявки)) = ? 
                                    AND NOT pc_id IS NULL;''', (selected_year,))
                data9 = cursor.fetchall()
                # ЗАСТРЕВАНИЯ В МЕСЯЦ ГОРОДА
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                    WHERE NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND Причина = 'Застревание' 
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ? 
                                    AND NOT pc_id IS NULL'''),
                               (f'{month_list.zfill(2)}', f'{str(selected_year)}',))
                data3 = cursor.fetchall()
                # НЕИСПРАВНОСТИ ЗА МЕСЯЦ ГОРОДА
                cursor.execute((f'''SELECT count(Причина) FROM {table_name} z
                                    WHERE NOT LOWER(Комментарий) LIKE '%скачок%' 
                                    AND NOT LOWER(Комментарий) LIKE '%электр%' AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%' AND NOT LOWER(Комментарий) LIKE '%пож%'
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%') 
                                    AND Причина IN ('Неисправность', 'Остановлен')
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ? 
                                    AND NOT pc_id IS NULL'''),
                               (f'{month_list.zfill(2)}', f'{str(selected_year)}',))
                data4 = cursor.fetchall()
                # ЛОЖНЫЕ ТЕКУЩЕГО МЕСЯЦА
                cursor.execute((f'''SELECT count(Комментарий) FROM {table_name} z
                                    WHERE (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ? 
                                    AND NOT pc_id IS NULL'''),
                               (f'{month_list.zfill(2)}', f'{str(selected_year)}',))
                data7 = cursor.fetchall()
                # ПРОЦЕНТЫ В КРУГУ СТАТИСТИКИ
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent1 = '%.1f' % ((data3[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent1 = '0'
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent2 = '%.1f' % ((data4[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent2 = '0'
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent3 = '%.1f' % ((data7[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent3 = '0'

                # СТАТИСТИКА ЗАСТРЕВАНИЙ
                cursor.execute((f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE Причина = ?
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ? 
                                    AND NOT pc_id IS NULL;'''),('Застревание', selected_year))
                data10 = cursor.fetchall()
                # ГРАФИК НЕИСПРАВНОСТЕЙ СТОЛБЧАТЫЙ
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE Причина IN ('Неисправность', 'Остановлен')
                                    AND NOT LOWER(Комментарий) LIKE '%электр%'
                                    AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                    AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%'
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ? 
                                    AND NOT pc_id IS NULL;''', (selected_year,))
                data12 = cursor.fetchall()
                # ГРАФИК ЛОЖНЫХ СТОЛБЧАТЫЙ
                sql_query = f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE '''
                params = []
                if town:
                    sql_query += "Город = ? AND "
                    params.append(town)
                sql_query += '''(LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                    AND NOT pc_id IS NULL;'''
                params.append(selected_year)
                cursor.execute(sql_query, tuple(params))
                data13 = cursor.fetchall()
                # ЛИНЕЙНЫЕ В МЕСЯЦ (ВСЕ ГОРОДА)
                cursor.execute(f'''SELECT count(Причина) FROM {table_name} z
                                    WHERE Причина = ?
                                    AND z.Дата_запуска IS Null
                                    AND NOT pc_id IS NULL''', ('Линейная',))
                data6 = cursor.fetchall()
                # УК ЗАЯВКИ (ВСЕ ГОРОДА)
                cursor.execute(f'''SELECT count(*) FROM {table_name} z
                                    WHERE Дата_запуска IS NULL
                                    AND Причина = ?
                                    AND NOT pc_id IS NULL''', ('УК',))
                data15 = cursor.fetchall()
            # ЭТО ЕСЛИ ВЫБРАЛИ НА САЙТЕ КОНКРЕТНЫЙ ГОРОД
            else:
                cursor.execute(
                    f'''
                    SELECT
                        COUNT(CASE 
                            WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = ?
                             AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                            THEN 1 END) AS vsego,
                        COUNT(CASE 
                            WHEN Причина = 'Остановлен'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS stopped,
                        COUNT(CASE 
                            WHEN Причина = 'Линейная'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS lineynaya,
                        COUNT(CASE 
                            WHEN Причина = 'Связь'
                             AND z.Дата_запуска IS NULL
                            THEN 1 END) AS svyaz
                    FROM {table_name} z
                    JOIN goroda g ON z.id_город = g.id
                    WHERE Город = ?
                      AND pc_id IS NOT NULL
                    ''',
                    (month_list, selected_year, town))

                query = cursor.fetchall()

                # КОЛ-ВО ЛИФТОВ ВЫБРАННОГО ГОРОДА
                cursor.execute('''SELECT count(z.id)
                                    FROM lifts z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE Город = ?
                                    AND d.is_active = 1''', (town,))
                data1 = cursor.fetchall()
                # ТЕКУЩИЕ ЗАЯВКИ
                cursor.execute(f'''SELECT count(*) FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Дата_запуска IS NULL
                                    AND NOT Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК')
                                    AND Город = ?
                                    AND NOT pc_id IS NULL''', (town,))
                data14 = cursor.fetchall()
                # ЗАЯВКИ УК
                cursor.execute(f'''SELECT count(*) FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Дата_запуска IS NULL
                                    AND Причина = ?
                                    AND Город = ?
                                    AND NOT pc_id IS NULL''', ('УК', town,))
                data15 = cursor.fetchall()
                # ГОДОВАЯ СТАТИСТИКА
                sql_query = f'''SELECT
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN EXTRACT(MONTH FROM FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE '''
                params = []
                if town:
                    sql_query += "Город = ? AND "
                    params.append(town)
                sql_query += '''EXTRACT(YEAR FROM FROM_UNIXTIME(Дата_заявки)) = ?
                                    AND NOT pc_id IS NULL;'''
                params.append(selected_year)
                cursor.execute(sql_query, tuple(params))
                data9 = cursor.fetchall()
                # ЗАСТРЕВАНИЯ В МЕСЯЦ ГОРОДА
                cursor.execute(
                    f'''SELECT COUNT(Причина)
                        FROM {table_name} z
                        JOIN goroda g ON z.id_город = g.id
                        WHERE NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                          AND Причина = ?
                          AND Город = ?
                          AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                          AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                          AND pc_id IS NOT NULL''',
                    ('Застревание', town, f'{month_list.zfill(2)}', str(selected_year)))
                data3 = cursor.fetchall()
                # НЕИСПРАВНОСТИ ЗА МЕСЯЦ ГОРОДА
                cursor.execute(f'''SELECT count(Причина) FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Город = ?
                                    AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                    AND NOT LOWER(Комментарий) LIKE '%электр%'
                                    AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%'
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND Причина IN ('Неисправность', 'Остановлен')
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                    AND NOT pc_id IS NULL''',
                               (town, month_list.zfill(2), str(selected_year)))
                data4 = cursor.fetchall()
                # ЛОЖНЫЕ ТЕКУЩЕГО МЕСЯЦА
                cursor.execute(f'''SELECT count(Комментарий) FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Город = ?
                                    AND (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                    AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                    AND NOT pc_id IS NULL''',
                               (town, month_list.zfill(2), str(selected_year)))
                data7 = cursor.fetchall()
                # ПРОЦЕНТЫ В КРУГУ СТАТИСТИКИ
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent1 = '%.1f' % ((data3[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent1 = '0'
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent2 = '%.1f' % ((data4[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent2 = '0'
                if data3[0][0] + data4[0][0] + data7[0][0] != 0:
                    procent3 = '%.1f' % ((data7[0][0] / (data3[0][0] + data4[0][0] + data7[0][0])) * 100)
                else:
                    procent3 = '0'

                # СТАТИСТИКА ЗАСТРЕВАНИЙ
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE Город = ?
                                    AND Причина = ?
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                    AND NOT pc_id IS NULL;''', (town, 'Застревание', selected_year))
                data10 = cursor.fetchall()
                # ГРАФИК НЕИСПРАВНОСТЕЙ СТОЛБЧАТЫЙ
                sql_query = f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN doma d ON z.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.id_город = g.id
                                    WHERE '''
                params = []
                if town:
                    sql_query += "Город = ? AND "
                    params.append(town)
                sql_query += '''Причина IN ('Неисправность', 'Остановлен')
                                    AND NOT LOWER(Комментарий) LIKE '%электр%'
                                    AND NOT LOWER(Комментарий) LIKE '%скачок%'
                                    AND NOT LOWER(Комментарий) LIKE '%фаз%'
                                    AND NOT (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%'
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                    AND NOT pc_id IS NULL;'''
                params.append(selected_year)
                cursor.execute(sql_query, tuple(params))
                data12 = cursor.fetchall()
                # ГРАФИК ЛОЖНЫХ СТОЛБЧАТЫЙ
                cursor.execute(f'''SELECT
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 1 THEN 1 END) AS January,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 2 THEN 1 END) AS February,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 3 THEN 1 END) AS March,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 4 THEN 1 END) AS April,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 5 THEN 1 END) AS May,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 6 THEN 1 END) AS June,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 7 THEN 1 END) AS July,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 8 THEN 1 END) AS August,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 9 THEN 1 END) AS September,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 10 THEN 1 END) AS October,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 11 THEN 1 END) AS November,
                                    COUNT(CASE WHEN MONTH(FROM_UNIXTIME(Дата_заявки)) = 12 THEN 1 END) AS December
                                    FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Город = ?
                                    AND (LOWER(Комментарий) LIKE '%ложная%' OR LOWER(Комментарий) LIKE '%на момент%')
                                    AND YEAR(FROM_UNIXTIME(Дата_заявки)) = ?
                                    AND NOT pc_id IS NULL;''', (town, selected_year))
                data13 = cursor.fetchall()

                # ЛИНЕЙНЫЕ В МЕСЯЦ ГОРОДА
                cursor.execute(f'''SELECT count(Причина) FROM {table_name} z
                                    JOIN goroda g ON z.id_город = g.id
                                    WHERE Причина = ?
                                    AND z.Дата_запуска IS Null
                                    AND Город = ?
                                    AND NOT pc_id IS NULL''', ('Линейная', town,))
                data6 = cursor.fetchall()

    return jsonify({'data1': data1,
                    'vsego': query[0][0],
                    'stopped': query[0][1],
                    'lineynaya': query[0][2],
                    'svyaz': query[0][3],
                    'data3': data3,
                    'data4': data4,
                    'data6': data6,
                    'data7': data7,
                    'data9': data9,
                    'data10': data10,
                    'data12': data12,
                    'data13': data13,
                    'data14': data14,
                    'data15': data15,
                    'procent1': procent1,
                    'procent2': procent2,
                    'procent3': procent3})


@tester.route('/_postbutton', methods=['POST'])
@login_required
def _postbutton():
    data = request.get_json()
    city = data.get('city')
    adres = data.get('adres')
    date1 = data.get('date1')
    date2 = data.get('date2')

    return jsonify({'city': city, 'adres': adres, 'date1': date1, 'date2': date2})


@tester.route('/_get_city_for_poisk', methods=['POST'])
@login_required
def _get_city_for_poisk():
    data = request.get_json()
    town = data.get('city')
    db_file = session.get('db_file', 'osp.json')
    with open(f'{db_file}', 'r') as file:
        data = json.loads(file.read())
    host = data['db_host']
    user = data['db_user']
    password = data['db_password']
    port = data['db_port']
    database = data['db_name']
    try:
        with closing(mariadb.connect(
                user=user,
                password=password,
                host=host,
                port=port,
                database=database)) as connection:
            cursor = connection.cursor()
            cursor.execute('''SELECT s.улица, d.номер as дом, p.номер as Подъезд
                                FROM lifts z
                                JOIN padik p ON z.id_подъезд = p.id
                                JOIN doma d ON z.id_дом = d.id
                                JOIN street s ON d.id_улица = s.id
                                JOIN goroda g ON s.id_город = g.id
                                WHERE Город = ?
                                GROUP BY s.улица, дом, Подъезд
                                ORDER BY s.улица, дом, Подъезд''', (town,))
            adres = cursor.fetchall()
        return jsonify(adres)
    except Exception as e:
        print('Проблема в паспорте:', e)
        return render_template('error.html')


@tester.route('/_passport', methods=['GET', 'POST'])
@login_required
def _passport():
    # ОБРАЩЕНИЯ №0
    current_month_index = int((datetime.now(tz=None)).strftime("%m")) - 1
    current_year_index = int((datetime.now(tz=None)).strftime("%Y"))
    try:
        if request.method == 'GET':
            table_name = session.get('table_name', db_table)
            db_manager = DataBaseManager()
            town_url = request.args.get('selectedCity')
            with closing(db_manager.connect()) as connection:
                cursor = connection.cursor()
                cursor.execute(f'''SELECT DISTINCT
                                    g.город
                                    FROM passport pa
                                    JOIN lifts li ON pa.id_лифт = li.id
                                    JOIN doma d ON li.`id_дом` = d.id
                                    JOIN street s ON d.`id_улица` = s.id
                                    JOIN goroda g ON s.id_город = g.id''')
                data2 = cursor.fetchall()
                town = [city[0] for city in data2]

                cursor.execute(f'''SELECT z.Номер_заявки,
                                       FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                                       di.фио,
                                       g.город,
                                       concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                       z.Тип_лифта,
                                       z.Причина,
                                       m.фио,
                                       FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                                       z.Комментарий
                                       FROM {table_name} z
                                       JOIN workers di ON z.id_Диспетчер = di.id
                                       JOIN goroda g ON z.id_город = g.id
                                       JOIN street s ON z.id_улица = s.id
                                       JOIN doma d ON z.id_дом = d.id
                                       JOIN padik p ON z.id_подъезд = p.id
                                       JOIN workers m ON z.id_Механик = m.id
                                       WHERE Город = ?
                                       AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                       AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                       GROUP BY номер_заявки
                                       ORDER BY номер_заявки;''',
                               (town_url, str(current_month_index + 1).zfill(2), str(current_year_index)))
                data0 = cursor.fetchall()
                cursor.execute(f'''SELECT concat(u.улица, ', ',  d.номер, ', ',  p.`Номер`, ', ',  li.тип_лифта) as Адрес,
                        pa.завод_№ as Заводской_номер,
                          pa.изготовитель as Изготовитель,
                          pa.модель as Модель,
                          pa.год_ввода as Год_ввода,
                          pa.год_изготовления as Год_изготовления,
                          pa.грузопод as Грузоподъемность,
                          pa.этажн as Этажность,
                          pa.кол_во_канатов as Кол_во_канатов,
                          pa.длина_канатов as Длина_канатов,
                          pa.диаметр_канатов as Диаметр_канатов,
                          pa.редуктор_леб as Редуктор_лебедки,
                          pa.двигатель_леб as двигатель_лебедки,
                          pa.шкив_канат as Шкив_канатоведущий,
                          pa.отводной_блок as Отводной_блок,
                          pa.частотник as Частотный_преобразователь,
                          pa.рег_привод_двер as Регулируемый_привод_дверей,
                          pa.нерег_привод_двер as Нерегулируемый_привод_дверей
                      FROM passport pa
                      JOIN lifts li ON pa.id_лифт = li.id
                      JOIN padik p ON li.`id_подъезд` = p.id
                      JOIN doma d ON li.id_дом = d.id
                      JOIN street u ON d.id_улица = u.id
                      JOIN goroda g ON u.`id_город` = g.id''')
                data1 = cursor.fetchall()
            return render_template('_passport.html', data0=data0, town=town, town_url=town_url, data1=data1)
        if request.method == 'POST':
            address = request.get_json()['adresList']
            table_name = session.get('table_name', db_table)
            town = request.get_json()['cityList']
            address = address.split(', ')
            current_year_index = int((datetime.now(tz=None)).strftime("%Y"))
            db_manager = DataBaseManager()
            # при выборе города меняется улица дом и падик в списке select html======================================
            with closing(db_manager.connect()) as connection:
                cursor = connection.cursor()
                cursor.execute('''SELECT concat(s.улица, ', ', d.номер, ', ', p.номер) AS Адрес,
                                    pa.завод_№ as Заводской_номер,
                                    pa.изготовитель as Изготовитель,
                                    pa.модель as Модель,
                                    pa.год_ввода as Год_ввода,
                                    pa.год_изготовления as Год_изготовления,
                                    pa.грузопод AS Грузоподъемность,
                                    pa.этажн as Этажность,
                                    pa.кол_во_канатов as Кол_во_канатов,
                                    pa.длина_канатов as Длина_канатов,
                                    pa.диаметр_канатов as Диаметр_канатов,
                                    pa.редуктор_леб as Редуктор_лебедки,
                                    pa.двигатель_леб AS Двигатель_лебедки,
                                    pa.шкив_канат as Шкив_канатоведущий,
                                    pa.отводной_блок as Отводной_блок,
                                    pa.частотник as Частотный_преобразователь,
                                    pa.рег_привод_двер as Регулируемый_привод_дверей,
                                    pa.нерег_привод_двер as Нерегулируемый_привод_дверей
                                    FROM passport pa
                                    JOIN lifts li ON pa.id_лифт = li.id
                                    JOIN padik p ON li.id_подъезд = p.id
                                    JOIN doma d ON li.id_дом = d.id
                                    JOIN street s ON d.id_улица = s.id
                                    JOIN goroda g ON s.`id_город` = g.id
                                    WHERE g.город = ?
                                    AND s.улица = ?
                                    AND d.номер = ?
                                    AND p.номер = ?
                                    GROUP BY Адрес
                                    ORDER BY Адрес
                                    ''', (town, address[0], address[1], address[2]))
                data1 = cursor.fetchall()
                # КОЛИЧЕСТВО ВСЕГО ОБРАЩЕНИЙ ЗА МЕСЯЦ АДРЕСА
                cursor.execute('''SELECT z.Номер_заявки,
                                   FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                                   di.фио,
                                   g.город,
                                   concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                   z.Тип_лифта,
                                   z.Причина,
                                   di.фио,
                                   FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                                   z.Комментарий
                                   FROM zayavki z
                                   JOIN workers di ON z.id_Диспетчер = di.id
                                   JOIN padik p ON z.id_подъезд = p.id
                                   JOIN doma d ON z.id_дом = d.id
                                   JOIN street s ON d.id_улица = s.id
                                   JOIN goroda g ON s.`id_город` = g.id
                                   WHERE Город = ?
                                   AND s.улица = ?
                                   AND d.номер = ?
                                   AND p.номер = ?
                                   AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                                   AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ?
                                   AND NOT pc_id IS NULL
                                   GROUP BY номер_заявки
                                   ORDER BY номер_заявки;''',
                               (town, address[0], address[1], address[2],
                                str(current_month_index + 1).zfill(2), str(current_year_index)))
                data0 = cursor.fetchall()
            return jsonify({'data1': data1,
                            'data2': data0,
                            'address': address})
    except Exception as e:
        print('Проблема в паспорте:', e)
        return render_template('error.html')


def get_results_from_db(address, city):
    db_manager = DataBaseManager()
    with closing(db_manager.connect()) as connection:
        cursor = connection.cursor()
        cursor.execute('''SELECT concat(u.улица, ', ',  d.номер, ', ',  p.`Номер`, ', ',  li.тип_лифта) as Адрес
                      FROM passport pa
                      JOIN lifts li ON pa.id_лифт = li.id
                      JOIN padik p ON li.`id_подъезд` = p.id
                      JOIN doma d ON li.id_дом = d.id
                      JOIN street u ON d.id_улица = u.id
                      JOIN goroda g ON u.`id_город` = g.id AND g.Город = ?
                      WHERE LOWER(concat(u.улица, ', ',  d.номер, ', ',  p.`Номер`, ', ',  li.тип_лифта)) LIKE LOWER(?)
                      AND NOT pc_id IS NULL''', (city, f"%{address}%"))
        results = cursor.fetchall()
    return results


@tester.route('/search', methods=['POST'])
@login_required
def search():
    address = request.get_json()['address']
    city = request.get_json()['city']
    results = get_results_from_db(address, city)
    return jsonify(results)


# За сколько дней считаются проблемные лифты. Для локальной проверки на старой копии базы
# можно задать TOP_BAD_DAYS в .env (не больше 20000: иначе дата уйдёт раньше 1970 года и строк не будет)
TOP_BAD_DAYS = int(os.getenv('TOP_BAD_DAYS', 14))
# Заявок по связи мало: за 14 дней повторяются 1-2 лифта, за 90 дней список заполняется
TOP_BAD_SVYAZ_DAYS = int(os.getenv('TOP_BAD_SVYAZ_DAYS', 90))


@tester.route('/_top_bad', methods=['GET', 'POST'])
@login_required
def _top_bad():
    if request.method == 'GET':
        town = request.args.get('selectedCity')
        mode = request.args.get('mode', '')
        table_name = session.get('table_name', db_table)
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    if mode == 'svyaz':
                        cursor.execute(f'''SELECT g.город,
                                            concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                            z.Тип_лифта,
                                            COUNT(concat(s.улица, ', ', d.номер, ', ', p.номер)) as address_count,
                                            MAX(z.id_лифт)
                                            FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            JOIN street s ON z.id_улица = s.id
                                            JOIN doma d ON z.id_дом = d.id
                                            JOIN padik p ON z.id_подъезд = p.id
                                            WHERE Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_SVYAZ_DAYS} DAY))
                                            AND NOT pc_id IS NULL AND z.Причина = "Связь"
                                            GROUP BY g.город, Адрес, Тип_лифта
                                            ORDER BY address_count DESC
                                            LIMIT 30;''')
                    else:
                        cursor.execute(f'''SELECT g.город,
                                            concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                            z.Тип_лифта,
                                            COUNT(concat(s.улица, ', ', d.номер, ', ', p.номер)) as address_count,
                                            MAX(z.id_лифт)
                                            FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            JOIN street s ON z.id_улица = s.id
                                            JOIN doma d ON z.id_дом = d.id
                                            JOIN padik p ON z.id_подъезд = p.id
                                            WHERE Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_DAYS} DAY))
                                            AND NOT (LOWER(Комментарий) LIKE '%скачок%'
                                            OR LOWER(Комментарий) LIKE '%напряж%' OR LOWER(Комментарий) LIKE '%фаз%'
                                            OR LOWER(Комментарий) LIKE '%отсутствие электр%' OR LOWER(Комментарий) LIKE '%свет%'
                                            OR LOWER(Комментарий) LIKE '%пож%' OR LOWER(Комментарий) LIKE '%вандал%'
                                            OR LOWER(Комментарий) LIKE '%на момент%' OR LOWER(Комментарий) LIKE '%ложн%')
                                            AND NOT pc_id IS NULL AND NOT z.Причина IN ("Линейная", "Связь", "Т.О.", "УК")
                                            GROUP BY g.город, Адрес, Тип_лифта
                                            ORDER BY address_count DESC
                                            LIMIT 30;''')
                    data1 = cursor.fetchall()
                return render_template('_top_bad.html', data1=data1, mode=mode,
                                       days_limit=TOP_BAD_SVYAZ_DAYS if mode == 'svyaz' else TOP_BAD_DAYS)
            except Exception as e:
                print('Проблема в наихудших:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    if mode == 'svyaz':
                        cursor.execute(f'''SELECT g.город,
                                            concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                            z.Тип_лифта,
                                            COUNT(concat(s.улица, ', ', d.номер, ', ', p.номер)) as address_count,
                                            MAX(z.id_лифт)
                                            FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            JOIN street s ON z.id_улица = s.id
                                            JOIN doma d ON z.id_дом = d.id
                                            JOIN padik p ON z.id_подъезд = p.id
                                            WHERE Город = ? AND Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_SVYAZ_DAYS} DAY))
                                            AND NOT pc_id IS NULL AND z.Причина = "Связь"
                                            GROUP BY g.город, Адрес, Тип_лифта
                                            ORDER BY address_count DESC
                                            LIMIT 30;''', (town,))
                    else:
                        cursor.execute(f'''SELECT g.город,
                                            concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                            z.Тип_лифта,
                                            COUNT(concat(s.улица, ', ', d.номер, ', ', p.номер)) as address_count,
                                            MAX(z.id_лифт)
                                            FROM {table_name} z
                                            JOIN goroda g ON z.id_город = g.id
                                            JOIN street s ON z.id_улица = s.id
                                            JOIN doma d ON z.id_дом = d.id
                                            JOIN padik p ON z.id_подъезд = p.id
                                            WHERE Город = ? AND Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_DAYS} DAY))
                                            AND NOT (LOWER(Комментарий) LIKE '%скачок%'
                                            OR LOWER(Комментарий) LIKE '%напряж%' OR LOWER(Комментарий) LIKE '%фаз%'
                                            OR LOWER(Комментарий) LIKE '%отсутствие электр%' OR LOWER(Комментарий) LIKE '%свет%'
                                            OR LOWER(Комментарий) LIKE '%пож%' OR LOWER(Комментарий) LIKE '%вандал%'
                                            OR LOWER(Комментарий) LIKE '%на момент%' OR LOWER(Комментарий) LIKE '%ложн%')
                                            AND NOT pc_id IS NULL
                                            AND NOT z.Причина IN ("Линейная", "Связь", "Т.О.", "УК")
                                            GROUP BY g.город, Адрес, Тип_лифта
                                            ORDER BY address_count DESC
                                            LIMIT 30;''', (town,))
                    data1 = cursor.fetchall()
                return render_template('_top_bad.html', data1=data1, mode=mode,
                                       days_limit=TOP_BAD_SVYAZ_DAYS if mode == 'svyaz' else TOP_BAD_DAYS)
            except Exception as e:
                print('Проблема в наихудших:', e)
                return render_template('error.html')
    if request.method == 'POST':
        table_name = session.get('table_name', db_table)
        db_manager = DataBaseManager()
        data = request.get_json()
        city = data['city']
        adres = data['adres']
        adres = adres.split(', ')
        lift = data['lift']
        mode = data.get('mode', '')
        try:
            with closing(db_manager.connect()) as connection:
                cursor = connection.cursor()
                if mode == 'svyaz':
                    cursor.execute(f'''SELECT z.Номер_заявки,
                                          FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                                          di.фио,
                                          g.город,
                                          concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                          z.Тип_лифта,
                                          z.Причина,
                                          m.фио,
                                          FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                                          z.Комментарий,
                                          z.Дата_запуска - z.Дата_заявки
                                          FROM {table_name} z
                                          JOIN workers di ON z.id_диспетчер = di.id
                                          JOIN goroda g ON z.id_город = g.id
                                          JOIN street s ON z.id_улица = s.id
                                          JOIN doma d ON z.id_дом = d.id
                                          JOIN padik p ON z.id_подъезд = p.id
                                          JOIN workers m ON z.id_механик = m.id
                                       WHERE Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_SVYAZ_DAYS} DAY))
                                       AND g.город = ?
                                       AND s.`Улица` = ?
                                       AND d.`Номер` = ?
                                       AND p.`Номер` = ?
                                       AND z.`Тип_лифта` = ?
                                       AND z.Причина = "Связь"
                                       AND NOT pc_id is NULL
                                       ORDER BY z.Дата_заявки DESC;''', (city, adres[0], adres[1], adres[2], lift))
                else:
                    cursor.execute(f'''SELECT z.Номер_заявки,
                                          FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                                          di.фио,
                                          g.город,
                                          concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                                          z.Тип_лифта,
                                          z.Причина,
                                          m.фио,
                                          FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                                          z.Комментарий,
                                          z.Дата_запуска - z.Дата_заявки
                                          FROM {table_name} z
                                          JOIN workers di ON z.id_диспетчер = di.id
                                          JOIN goroda g ON z.id_город = g.id
                                          JOIN street s ON z.id_улица = s.id
                                          JOIN doma d ON z.id_дом = d.id
                                          JOIN padik p ON z.id_подъезд = p.id
                                          JOIN workers m ON z.id_механик = m.id
                                       WHERE Дата_заявки >= UNIX_TIMESTAMP(DATE_SUB(NOW(), INTERVAL {TOP_BAD_DAYS} DAY))
                                       AND NOT (LOWER(Комментарий) LIKE '%скачок%'
                                       OR LOWER(Комментарий) LIKE '%напряж%' OR LOWER(Комментарий) LIKE '%фаз%'
                                       OR LOWER(Комментарий) LIKE '%отсутствие электр%' OR LOWER(Комментарий) LIKE '%свет%'
                                       OR LOWER(Комментарий) LIKE '%пож%' OR LOWER(Комментарий) LIKE '%вандал%'
                                       OR LOWER(Комментарий) LIKE '%на момент%' OR LOWER(Комментарий) LIKE '%ложн%')
                                       AND g.город = ?
                                       AND s.`Улица` = ?
                                       AND NOT z.Причина in ("Линейная", "Связь", "Т.О.", "УК")
                                       AND d.`Номер` = ?
                                       AND p.`Номер` = ?
                                       AND z.`Тип_лифта` = ?
                                       AND NOT pc_id is NULL
                                       ORDER BY z.Дата_заявки DESC;''', (city, adres[0], adres[1], adres[2], lift))
                query_bd = cursor.fetchall()

                query = []
                for row in query_bd:
                    query.append({
                        'Номер_заявки': row[0],
                        'Дата_заявки': row[1],
                        'Диспетчер': row[2],
                        'Город': row[3],
                        'Адрес': row[4],
                        'Тип_лифта': row[5],
                        'Причина': row[6],
                        'Механик': row[7],
                        'Дата_запуска': row[8],
                        'Комментарий': row[9],
                        'Ремонт': repair_text(row[10]),
                    })
            return jsonify({'query_bd': query})
        except Exception as e:
            print('Проблема в наихудших:', e)
            return render_template('error.html')


@tester.route('/_obrasch', methods=['GET', 'POST'])
@login_required
def _obrasch():
    # ОБРАЩЕНИЯ №1
    if request.method == 'GET':
        table_name = session.get('table_name', db_table)
        selected_year = request.args.get('year', type=int) or int((datetime.now(tz=None)).strftime("%Y"))
        town = request.args.get('selectedCity')
        month = request.args.get('monthList')
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ?
                               AND DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ? AND NOT pc_id is NULL
                               GROUP BY z.id
                               ORDER BY z.id;''',
                                   (f'{month.zfill(2)}', f'{str(selected_year)}',))
                    data1 = cursor.fetchall()
                return render_template('_obrasch.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Город = ? AND 
                               DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%m') = ? AND 
                               DATE_FORMAT(FROM_UNIXTIME(Дата_заявки), '%Y') = ? AND 
                               NOT pc_id is NULL
                               GROUP BY z.id
                               ORDER BY z.id;''',
                                   (town, month.zfill(2), str(selected_year)))
                    data1 = cursor.fetchall()
                return render_template('_obrasch.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')

@tester.route('/_svyaz', methods=['GET', 'POST'])
@login_required
def _svyaz():
    # ОБРАЩЕНИЯ №1
    if request.method == 'GET':
        table_name = session.get('table_name', db_table)
        current_year_index = int((datetime.now(tz=None)).strftime("%Y"))
        town = request.args.get('selectedCity')
        month = request.args.get('monthList')
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute((f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE NOT pc_id IS NULL
                               AND z.Причина = ?
                               AND z.Дата_запуска IS Null
                               GROUP BY z.id
                               ORDER BY z.id;'''),('Связь',))
                    data1 = cursor.fetchall()
                return render_template('_svyaz.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Город = ?
                               AND NOT pc_id IS NULL
                               AND z.Причина = ?
                               AND z.Дата_запуска IS Null
                               GROUP BY z.id
                               ORDER BY z.id;''', (town, 'Связь'))
                    data1 = cursor.fetchall()
                return render_template('_svyaz.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')

@tester.route('/_uk', methods=['GET', 'POST'])
@login_required
def _uk():
    # ОБРАЩЕНИЯ №1
    if request.method == 'GET':
        table_name = session.get('table_name', db_table)
        current_year_index = int((datetime.now(tz=None)).strftime("%Y"))
        town = request.args.get('selectedCity')
        month = request.args.get('monthList')
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute((f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE NOT pc_id IS NULL
                               AND z.Причина = ?
                               AND z.Дата_запуска IS Null
                               GROUP BY z.id
                               ORDER BY z.id;'''),('УК',))
                    data1 = cursor.fetchall()
                return render_template('_uk.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Город = ?
                               AND NOT pc_id IS NULL
                               AND z.Причина = ?
                               AND z.Дата_запуска IS Null
                               GROUP BY z.id
                               ORDER BY z.id;''', (town, 'УК'))
                    data1 = cursor.fetchall()
                return render_template('_uk.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')

@tester.route('/_tekuschie', methods=['GET', 'POST'])
@login_required
def _tekuschie():
    # ТЕКУЩИЕ ЗАЯВКИ
    if request.method == 'GET':
        table_name = session.get('table_name', db_table)
        town = request.args.get('selectedCity')
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Дата_запуска IS NULL 
                               AND NOT z.Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК') 
                               AND NOT pc_id IS NULL''')
                    data1 = cursor.fetchall()
                return render_template('_tekuschie.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute((f'''SELECT z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Дата_запуска IS NULL 
                               AND NOT z.Причина IN ('Линейная', 'Остановлен', 'Связь', 'УК') 
                               AND Город = ?
                               AND NOT pc_id IS NULL'''),(town,))
                    data1 = cursor.fetchall()
                return render_template('_tekuschie.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в обращениях:', e)
                return render_template('error.html')


@tester.route('/_stat', methods=['GET', 'POST'])
@login_required
def _stat():
    # statistica
    if request.method == 'GET':
        table_name = session.get('table_name', db_table)
        db_manager = DataBaseManager()
        selected_year = request.args.get('year', type=int)
        try:
            with closing(db_manager.connect()) as connection:
                cursor = connection.cursor()
                cursor.execute(f'''SELECT DISTINCT YEAR(FROM_UNIXTIME(Дата_заявки)) as y
                                FROM {table_name}
                                WHERE NOT pc_id IS NULL
                                ORDER BY y DESC;''')
                years = [row[0] for row in cursor.fetchall()]
                if selected_year is None and years:
                    selected_year = years[0]
                year_filter = ''
                if selected_year:
                    year_filter = f'AND YEAR(FROM_UNIXTIME(Дата_заявки)) = {int(selected_year)}'
                cursor.execute(f'''SELECT Город,
                                    CASE
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'January' THEN 'Январь'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'February' THEN 'Февраль'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'March' THEN 'Март'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'April' THEN 'Апрель'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'May' THEN 'Май'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'June' THEN 'Июнь'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'July' THEN 'Июль'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'August' THEN 'Август'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'September' THEN 'Сентябрь'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'October' THEN 'Октябрь'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'November' THEN 'Ноябрь'
                                    WHEN MONTHNAME(FROM_UNIXTIME(Дата_заявки)) = 'December' THEN 'Декабрь'
                                    END AS месяц,
                                    COUNT(*) as всего_заявок,

                                    SUM(CASE WHEN Причина IN ('Остановлен', 'Неисправность')
                                    AND NOT LOWER(Комментарий) LIKE '%на момент осмотра%'
                                    AND NOT LOWER(Комментарий) LIKE '%ложн%'
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%' THEN 1 ELSE 0 END) as Неисправность,

                                    SUM(CASE WHEN Причина = 'Застревание'
                                    AND NOT LOWER(Комментарий) LIKE '%на момент осмотра%'
                                    AND NOT LOWER(Комментарий) LIKE '%ложн%'
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%' THEN 1 ELSE 0 END) as Застревание,

                                    SUM(CASE WHEN Причина = 'Линейная'
                                    AND NOT LOWER(Комментарий) LIKE '%на момент осмотра%'
                                    AND NOT LOWER(Комментарий) LIKE '%ложн%'
                                    AND NOT LOWER(Комментарий) LIKE '%пож%'
                                    AND NOT LOWER(Комментарий) LIKE '%вандал%' THEN 1 ELSE 0 END) as Линейные,

                                    SUM(CASE WHEN Причина = 'Связь'
                                    OR LOWER(Комментарий) LIKE '%пож%'
                                    OR LOWER(Комментарий) LIKE '%ложн%'
                                    OR LOWER(Комментарий) LIKE '%на момент осмотра%'
                                    OR LOWER(Комментарий) LIKE '%вандал%'
                                    THEN 1 ELSE 0 END) as Прочее
                                FROM {table_name} z
                                JOIN goroda g ON z.id_город = g.id
                                WHERE NOT pc_id IS NULL
                                {year_filter}
                                GROUP BY Город, месяц
                                ORDER BY Город, Дата_заявки, месяц;''')
                statistic = cursor.fetchall()
            return render_template('_stat.html', statistic=statistic, years=years, selected_year=selected_year)
        except Exception as e:
            print('Проблема в stat:', e)
            return render_template('error.html')


def _load_analytics(cursor, table_name, selected_year):
    # Данные для страниц аналитики: год, список годов, сводка и строки заявок
    cursor.execute(f'''SELECT YEAR(FROM_UNIXTIME(Дата_заявки)), MONTH(FROM_UNIXTIME(Дата_заявки)), COUNT(*)
                    FROM {table_name}
                    WHERE NOT pc_id IS NULL
                    GROUP BY 1, 2;''')
    monthly = {(row[0], row[1]): row[2] for row in cursor.fetchall()}
    years = sorted({year for year, _ in complete_months(monthly)}, reverse=True)
    if selected_year not in years:
        selected_year = years[0] if years else None
    if not selected_year:
        return None, years, None, [], monthly
    cursor.execute(f'''SELECT g.город,
                    YEAR(FROM_UNIXTIME(z.Дата_заявки)),
                    MONTH(FROM_UNIXTIME(z.Дата_заявки)),
                    z.Причина,
                    z.Дата_запуска - z.Дата_заявки,
                    {FALSE_TICKET_SQL},
                    d.is_active = 1,
                    z.id_лифт,
                    ls.улица,
                    ld.номер,
                    lp.номер,
                    l.Тип_лифта
                    FROM {table_name} z
                    JOIN goroda g ON z.id_город = g.id
                    LEFT JOIN doma d ON z.id_дом = d.id
                    LEFT JOIN lifts l ON z.id_лифт = l.id
                    LEFT JOIN doma ld ON l.id_дом = ld.id
                    LEFT JOIN street ls ON ld.id_улица = ls.id
                    LEFT JOIN padik lp ON l.id_подъезд = lp.id
                    WHERE NOT z.pc_id IS NULL
                    AND YEAR(FROM_UNIXTIME(z.Дата_заявки)) IN (?, ?);''',
                   (selected_year, selected_year - 1))
    tickets = cursor.fetchall()
    cursor.execute('''SELECT g.город, COUNT(*)
                    FROM lifts l
                    JOIN doma d ON l.id_дом = d.id
                    JOIN street s ON d.id_улица = s.id
                    JOIN goroda g ON s.id_город = g.id
                    WHERE d.is_active = 1
                    GROUP BY g.город;''')
    lifts = {row[0]: row[1] for row in cursor.fetchall()}
    return selected_year, years, build_analytics(tickets, lifts, monthly, selected_year), tickets, monthly


def _load_period_faults(cursor, table_name, year, monthly):
    # Неисправности и ложные заявки за период страницы аналитики:
    # для блоков «На что обратить внимание» и «Механики».
    # Если исполнитель не указан (почти весь 2025 год), берём механика, принявшего заявку
    months, _ = choose_period(year, complete_months(monthly))
    reasons = ', '.join('?' for _ in DOWNTIME_REASONS)
    placeholders = ', '.join('?' for _ in months)
    cursor.execute(f'''SELECT z.id_лифт, g.город, s.улица, d.номер, p.номер, l.Тип_лифта, d.is_active = 1,
                    z.Номер_заявки, z.Дата_заявки, z.Дата_запуска, z.Комментарий,
                    COALESCE(z.id_исполнитель, z.id_механик), w.фио
                    FROM {table_name} z
                    LEFT JOIN lifts l ON z.id_лифт = l.id
                    LEFT JOIN doma d ON l.id_дом = d.id
                    LEFT JOIN street s ON d.id_улица = s.id
                    LEFT JOIN goroda g ON s.id_город = g.id
                    LEFT JOIN padik p ON l.id_подъезд = p.id
                    LEFT JOIN workers w ON COALESCE(z.id_исполнитель, z.id_механик) = w.id
                    WHERE NOT z.pc_id IS NULL
                    AND z.Причина IN ({reasons})
                    AND NOT {NOISE_TICKET_SQL}
                    AND YEAR(FROM_UNIXTIME(z.Дата_заявки)) = ?
                    AND MONTH(FROM_UNIXTIME(z.Дата_заявки)) IN ({placeholders})
                    ORDER BY z.Дата_заявки, z.id;''', (*DOWNTIME_REASONS, year, *months))
    return cursor.fetchall()


def _load_lift_activity(cursor, table_name, now):
    # Для статуса «Сейчас»: неисправности и ложные заявки за все годы, аргументы lift_status без now
    recent_start, base_start = status_period(now)
    reasons = ', '.join('?' for _ in DOWNTIME_REASONS)
    cursor.execute(f'''SELECT z.id_лифт,
                    MAX(z.Дата_заявки),
                    MAX(GREATEST(z.Дата_заявки, COALESCE(z.Дата_запуска, z.Дата_заявки))),
                    SUM(z.Дата_заявки >= ?),
                    SUM(z.Дата_заявки >= ? AND z.Дата_заявки < ?),
                    MIN(CASE WHEN z.Дата_запуска IS NULL THEN z.Дата_заявки END)
                    FROM {table_name} z
                    WHERE NOT z.pc_id IS NULL
                    AND NOT z.id_лифт IS NULL
                    AND z.Причина IN ({reasons})
                    AND NOT {NOISE_TICKET_SQL}
                    GROUP BY z.id_лифт;''', (recent_start, base_start, recent_start, *DOWNTIME_REASONS))
    return {row[0]: (row[1], row[2], int(row[3]), int(row[4]), row[5]) for row in cursor.fetchall()}


@tester.route('/_analytics')
@login_required
def _analytics():
    # Сводка для руководства
    table_name = session.get('table_name', db_table)
    db_manager = DataBaseManager()
    try:
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()
            selected_year, years, analytics, _, monthly = _load_analytics(
                cursor, table_name, request.args.get('year', type=int))
            attention = mechanics = None
            if analytics:
                now = int(datetime.now().timestamp())
                faults = _load_period_faults(cursor, table_name, selected_year, monthly)
                activity = _load_lift_activity(cursor, table_name, now)
                attention = build_attention(faults, analytics['per_lift'], activity, now)
                mechanics = build_mechanics(faults)
        return render_template('_analytics.html', a=analytics, years=years, selected_year=selected_year,
                               attention=attention, mechanics=mechanics)
    except Exception as e:
        print('Проблема в аналитике:', e)
        return render_template('error.html')


@tester.route('/_analytics/lift_tickets', endpoint='analytics_lift_tickets')
@login_required
def _analytics_lift_tickets():
    # Заявки одного лифта за период страницы города, для окна на этой странице
    table_name = session.get('table_name', db_table)
    db_manager = DataBaseManager()
    lift_id = request.args.get('lift', type=int)
    year = request.args.get('year', type=int)
    if lift_id is None or year is None:
        return jsonify({'error': 'Не указан лифт или год'}), 400
    try:
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()
            cursor.execute(f'''SELECT YEAR(FROM_UNIXTIME(Дата_заявки)), MONTH(FROM_UNIXTIME(Дата_заявки)), COUNT(*)
                            FROM {table_name}
                            WHERE NOT pc_id IS NULL
                            GROUP BY 1, 2;''')
            monthly = {(row[0], row[1]): row[2] for row in cursor.fetchall()}
            months, _ = choose_period(year, complete_months(monthly))
            if not months:
                return jsonify({'tickets': []})
            placeholders = ', '.join('?' for _ in months)
            cursor.execute(f'''SELECT z.Номер_заявки,
                            FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y %H:%i'),
                            z.Причина,
                            z.Дата_запуска - z.Дата_заявки,
                            z.Комментарий
                            FROM {table_name} z
                            JOIN doma d ON z.id_дом = d.id
                            WHERE NOT z.pc_id IS NULL
                            AND d.is_active = 1
                            AND z.id_лифт = ?
                            AND YEAR(FROM_UNIXTIME(z.Дата_заявки)) = ?
                            AND MONTH(FROM_UNIXTIME(z.Дата_заявки)) IN ({placeholders})
                            ORDER BY z.Дата_заявки DESC;''', (lift_id, year, *months))
            tickets = [ticket_view(*row) for row in cursor.fetchall()]
        return jsonify({'tickets': tickets})
    except Exception as e:
        print('Проблема в заявках лифта:', e)
        return jsonify({'error': 'Не удалось загрузить заявки'}), 500


@tester.route('/_analytics/city', endpoint='analytics_city')
@login_required
def _analytics_city():
    # Подробности по одному городу
    table_name = session.get('table_name', db_table)
    db_manager = DataBaseManager()
    city = request.args.get('city', '')
    try:
        with closing(db_manager.connect()) as connection:
            selected_year, years, analytics, tickets, monthly = _load_analytics(
                connection.cursor(), table_name, request.args.get('year', type=int))
        data = build_city(city, tickets, analytics, monthly, selected_year) if analytics else None
        if data is None:
            return redirect(url_for('_analytics'))
        return render_template('_analytics_city.html', c=data, years=years, selected_year=selected_year)
    except Exception as e:
        print('Проблема в аналитике города:', e)
        return render_template('error.html')


@tester.route('/_lift', endpoint='lift_card')
@login_required
def _lift_card():
    # Карточка одного лифта
    table_name = session.get('table_name', db_table)
    lift_id = request.args.get('id', type=int)
    period = request.args.get('period', type=int)
    if period not in LIFT_PERIODS:
        period = LIFT_DEFAULT_PERIOD
    if lift_id is None:
        return redirect(url_for('_analytics'))
    db_manager = DataBaseManager()
    try:
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()
            cursor.execute('''SELECT g.id, g.город, s.улица, d.номер, p.номер, l.Тип_лифта, d.is_active = 1
                            FROM lifts l
                            JOIN doma d ON l.id_дом = d.id
                            JOIN street s ON d.id_улица = s.id
                            JOIN goroda g ON s.id_город = g.id
                            LEFT JOIN padik p ON l.id_подъезд = p.id
                            WHERE l.id = ?;''', (lift_id,))
            row = cursor.fetchone()
            if row is None:
                return redirect(url_for('_analytics'))
            lift = {'id': lift_id, 'city_id': row[0], 'city': row[1],
                    'address': ', '.join(str(part) for part in row[2:5] if part),
                    'type': row[5], 'active': bool(row[6])}
            # Если исполнитель не указан (почти весь 2025 год), берём механика, принявшего заявку
            cursor.execute(f'''SELECT z.Номер_заявки,
                            z.Дата_заявки,
                            FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y %H:%i'),
                            YEAR(FROM_UNIXTIME(z.Дата_заявки)),
                            MONTH(FROM_UNIXTIME(z.Дата_заявки)),
                            z.Причина,
                            z.Дата_запуска,
                            z.Комментарий,
                            w.фио,
                            {FALSE_TICKET_SQL}
                            FROM {table_name} z
                            LEFT JOIN workers w ON COALESCE(z.id_исполнитель, z.id_механик) = w.id
                            WHERE z.id_лифт = ?
                            AND NOT z.pc_id IS NULL
                            ORDER BY z.Дата_заявки, z.id;''', (lift_id,))
            tickets = cursor.fetchall()

            now = datetime.now()
            months = lift_months(period, now, (tickets[0][3], tickets[0][4]) if tickets else None)
            start = int(datetime(months[0][0], months[0][1], 1).timestamp()) if period else 0
            reasons = ', '.join('?' for _ in DOWNTIME_REASONS)
            cursor.execute(f'''SELECT l.id, s.id_город, COUNT(z.id),
                            COALESCE(SUM(GREATEST(COALESCE(z.Дата_запуска, ?) - z.Дата_заявки, 0)), 0)
                            FROM lifts l
                            JOIN doma d ON l.id_дом = d.id
                            JOIN street s ON d.id_улица = s.id
                            LEFT JOIN {table_name} z ON z.id_лифт = l.id
                                AND NOT z.pc_id IS NULL
                                AND z.Дата_заявки >= ?
                                AND z.Причина IN ({reasons})
                                AND NOT {FALSE_TICKET_SQL}
                            WHERE d.is_active = 1
                            GROUP BY l.id, s.id_город;''', (int(now.timestamp()), start, *DOWNTIME_REASONS))
            fleet = cursor.fetchall()
        data = build_lift(lift, tickets, fleet, months, start, int(now.timestamp()))
        periods = [(3, '3 месяца'), (6, '6 месяцев'), (12, '12 месяцев'), (0, 'Всё время')]
        return render_template('_lift.html', l=data, period=period, periods=periods,
                               period_name='за ' + dict(periods)[period].lower())
    except Exception as e:
        print('Проблема в карточке лифта:', e)
        return render_template('error.html')


@tester.route('/_ostanov', methods=['GET', 'POST'])
@login_required
def _ostanov():
    # ОСТАНОВКИ №4
    if request.method == 'GET':
        town = request.args.get('selectedCity')
        table_name = session.get('table_name', db_table)
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute((f'''select z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE z.дата_запуска IS Null 
                               AND NOT (LOWER(Комментарий) LIKE 'ложная' OR LOWER(Комментарий) LIKE 'на момент')
                               AND Причина = ?
                               AND NOT pc_id is NULL
                                GROUP BY z.id
                                ORDER BY z.id;'''),('Остановлен',))
                    data1 = cursor.fetchall()
                return render_template('_ostanov.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в остановках:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''select z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Город = ?
                               AND z.дата_запуска IS Null
                               AND NOT LOWER(Комментарий) LIKE 'ложная'
                               AND Причина = ?
                               AND NOT pc_id IS NULL
                                GROUP BY z.id
                                ORDER BY z.id;''', (town, 'Остановлен'))
                    data1 = cursor.fetchall()
                return render_template('_ostanov.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в остановках:', e)
                return render_template('error.html')


@tester.route('/_lineynie', methods=['GET', 'POST'])
@login_required
def _lineynie():
    # ЛИНЕЙНЫЕ №4
    if request.method == 'GET':
        town = request.args.get('selectedCity')
        table_name = session.get('table_name', db_table)
        db_manager = DataBaseManager()
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute((f'''select z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE z.дата_запуска IS Null 
                               AND Причина = ?
                               AND NOT pc_id IS NULL
                                GROUP BY z.id
                                ORDER BY z.id;'''),('Линейная',))
                    data1 = cursor.fetchall()
                return render_template('_lineynie.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в остановках:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''select z.Номер_заявки,
                               FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') as Дата_заявки,
                               di.фио,
                               g.город,
                               concat(s.улица, ', ', d.номер, ', ', p.номер) as Адрес,
                               z.Тип_лифта,
                               uk.Название AS УК,
                               z.Причина,
                               m.фио,
                               FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') as Дата_запуска,
                               z.Комментарий,
                               z.Дата_заявки,
                               z.id_лифт
                               FROM {table_name} z
                               JOIN workers di ON z.id_Диспетчер = di.id
                               JOIN goroda g ON z.id_город = g.id
                               JOIN street s ON z.id_улица = s.id
                               JOIN doma d ON z.id_дом = d.id
                               JOIN padik p ON z.id_подъезд = p.id
                               JOIN workers m ON z.id_Механик = m.id
                               LEFT JOIN uk ON d.id_ук = uk.id
                               WHERE Город = ?
                               AND z.дата_запуска IS Null
                               AND Причина = ?
                               AND NOT pc_id IS NULL
                                GROUP BY z.id
                                ORDER BY z.id;''', (town, 'Линейная'))
                    data1 = cursor.fetchall()
                return render_template('_lineynie.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в остановках:', e)
                return render_template('error.html')

@tester.route('/kolvo_lifts', methods=['GET', 'POST'])
@login_required
def kolvo_lifts():
    # КОЛИЧЕСТВО ЛИФТОВ У КОМПАНИИ
    if request.method == 'GET':
        db_manager = DataBaseManager()
        town = request.args.get('selectedCity')
        if town == 'all':
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute(f'''SELECT g.город,
                               s.`улица`,
                               d.`номер`,
                               p.`номер`,
                               Тип_лифта,
                               l.id
                               FROM lifts l
                               JOIN padik p ON l.id_подъезд = p.id
                               JOIN doma d ON l.id_дом = d.id
                               JOIN street s ON d.id_улица = s.id
                               JOIN goroda g ON s.id_город = g.id
                                WHERE d.is_active = 1
                                ORDER BY g.город, s.улица, d.номер, p.`Номер`,  Тип_лифта''')
                    data1 = cursor.fetchall()
                return render_template('kolvo_lifts.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в колво-лифтах:', e)
                return render_template('error.html')
        else:
            try:
                with closing(db_manager.connect()) as connection:
                    cursor = connection.cursor()
                    cursor.execute('''SELECT g.город,
                               s.`улица`,
                               d.`номер`,
                               p.`номер`,
                               Тип_лифта,
                               l.id
                               FROM lifts l
                               JOIN padik p ON l.id_подъезд = p.id
                               JOIN doma d ON l.id_дом = d.id
                               JOIN street s ON d.id_улица = s.id
                               JOIN goroda g ON s.id_город = g.id
                               WHERE город = ?
                               AND d.is_active = 1
                               ORDER BY s.улица, d.номер, p.`Номер`, Тип_лифта''', (town,))
                    data1 = cursor.fetchall()
                return render_template('kolvo_lifts.html', data1=data1, town=town)
            except Exception as e:
                print('Проблема в колво-лифтах:', e)
                return render_template('error.html')


# ---------------------------------------------------------------------------------------------------------------------#
# ---------------------------------------------------------------------------------------------------------------------#
# ---------------------------------------------------------------------------------------------------------------------#
# -----------------------------------------------!!!ALARM!!!-----------------------------------------------------------#
def get_db_manager():
    return DataBaseManager()


def fetch_addresses(cursor, city, uk_id=None):
    query = '''SELECT concat(s.улица, ', ', d.номер, ', ', p.номер, ', ', l.Тип_лифта) as Адрес
                        FROM lifts l
                        JOIN padik p ON l.`id_подъезд` = p.id
                        JOIN doma d ON l.`id_дом` = d.id
                        JOIN street s ON d.`id_улица` = s.id
                        JOIN goroda g ON s.`id_город` = g.id
                        WHERE g.город = ?
                        AND d.is_active = 1'''
    params = [city]
    if uk_id:
        query += ' AND d.id_ук = ?'
        params.append(uk_id)
    query += ' LIMIT 500'
    cursor.execute(query, tuple(params))
    addresses = cursor.fetchall()

    return [address[0] for address in addresses]


def fetch_uk(cursor):
    cursor.execute("SELECT id, Название FROM uk WHERE is_active = 1 ORDER BY Название")
    return cursor.fetchall()


def fetch_uk_by_city(cursor, city):
    cursor.execute('''SELECT DISTINCT u.id, u.Название
                      FROM uk u
                      JOIN doma d ON d.id_ук = u.id
                      JOIN street s ON d.id_улица = s.id
                      JOIN goroda g ON s.id_город = g.id
                      WHERE g.Город = ?
                      AND u.is_active = 1
                      ORDER BY u.Название''', (city,))
    return cursor.fetchall()


def fetch_tickets(cursor, city, addresses=None, start_date=None, end_date=None, uk_id=None):
    query = '''SELECT
                    z.Номер_заявки,
                    FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y, %H:%i') AS Дата_заявки,
                    di.фио,
                    g.город,
                    CONCAT(s.улица, ', ', d.номер, ', ', p.номер, ', ', z.Тип_лифта) AS Адрес,
                    uk.Название AS УК,
                    z.Причина,
                    m1.фио AS Принял,
                    m2.фио as Исполнил,
                    FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y, %H:%i') AS Дата_запуска,
                    z.Комментарий,
                    z.id_лифт
                FROM zayavki z
                JOIN workers di ON z.id_Диспетчер = di.id
                JOIN goroda g ON z.id_город = g.id
                JOIN street s ON z.id_улица = s.id
                JOIN doma d ON z.id_дом = d.id
                JOIN padik p ON z.id_подъезд = p.id
                JOIN workers m1 ON z.id_Механик = m1.id
                LEFT JOIN workers m2 ON z.id_исполнитель = m2.id
                LEFT JOIN uk ON d.id_ук = uk.id
                WHERE g.город = ?
                AND NOT pc_id IS NULL
                '''

    params = [city]

    if uk_id:
        query += " AND d.id_ук = ?"
        params.append(uk_id)

    if addresses:
        query += " AND (? = '' OR CONCAT(s.улица, ', ', d.номер, ', ', p.номер, ', ', z.Тип_лифта) like ?)"
        params.extend([addresses, f'%{addresses}%'])
    if start_date:
        if end_date is None:
            end_date = int(datetime.now().timestamp())
        query += " AND z.Дата_заявки BETWEEN ? AND ?"
        params.extend([start_date, end_date])
    query += " ORDER BY z.id desc LIMIT 1000;"

    cursor.execute(query, tuple(params))

    return cursor.fetchall()


def fetch_cities(cursor):
    cursor.execute("SELECT id, Город FROM goroda GROUP BY Город ORDER BY Город")
    cities_by_id = cursor.fetchall()

    return [city[-1] for city in cities_by_id]


@tester.route('/updateData', methods=['POST'])
@login_required
def updateData():
    if request.method == 'POST':
        db_manager = get_db_manager()

        data = request.get_json()
        city = data['cityList']
        uk_id = data.get('ukId') or None

        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()

            addresses = fetch_addresses(cursor, city, uk_id)
            tickets = fetch_tickets(cursor, city, uk_id=uk_id)
            uk = fetch_uk_by_city(cursor, city)

        return jsonify({'tickets': tickets, 'addresses': addresses, 'uk': uk})


@tester.route('/_search', methods=['GET', 'POST'])
@login_required
def _search():
    config_file = session.get('config_file')
    db_manager = get_db_manager()

    if request.method == 'GET':
        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()

            town = fetch_cities(cursor)
            addresses = fetch_addresses(cursor, town[0])
            uk = fetch_uk(cursor)

        return render_template('_search.html', town=town, addresses=addresses, uk=uk)

    if request.method == 'POST':
        city = request.form.get('city')
        addresses = request.form.get('addresses')
        start_calendar = request.form.get('start_calendar')
        end_calendar = request.form.get('end_calendar')
        uk_id = request.form.get('uk_id') or None

        start_date = None
        end_date = None
        if start_calendar:
            try:
                date_obj_start = datetime.strptime(start_calendar, '%Y-%m-%d')
                start_date = int(date_obj_start.timestamp())
            except ValueError:
                start_date = None

        if end_calendar:
            try:
                date_obj_end = datetime.strptime(end_calendar, '%Y-%m-%d')
                end_date = int(date_obj_end.timestamp())
            except ValueError:
                end_date = None

        with closing(db_manager.connect()) as connection:
            cursor = connection.cursor()

            tickets = fetch_tickets(cursor, city, addresses, start_date, end_date, uk_id)

        return jsonify({'data1': tickets})

    return render_template('_search.html')


@tester.route('/_monthly_stops')
@login_required
def monthly_stops():
    current_month = datetime.now().date().replace(day=1)
    year = request.args.get('year', current_month.year, type=int)
    month = request.args.get('monthList', current_month.month, type=int)
    try:
        month_start = datetime.strptime(
            request.args.get('month', f'{year:04d}-{month:02d}'), '%Y-%m'
        ).date()
        if not datetime(1970, 2, 1).date() <= month_start <= current_month:
            month_start = current_month
    except ValueError:
        month_start = current_month
    month_end = (month_start + timedelta(days=31)).replace(day=1)

    city = request.args.get('city', request.args.get('selectedCity', 'all'))
    table_name = session.get('table_name', db_table)
    with closing(get_db_manager().connect()) as connection:
        cursor = connection.cursor()
        cities = fetch_cities(cursor)
        cursor.execute(f"""
            SELECT YEAR(FROM_UNIXTIME(MIN(Дата_заявки)))
            FROM {table_name}
            WHERE Причина = ? AND pc_id IS NOT NULL AND id_лифт IS NOT NULL
        """, ('Остановлен',))
        first_year = cursor.fetchone()[0] or current_month.year
        first_year = max(1970, min(first_year, month_start.year))
        if city not in cities:
            city = 'all'
        city_filter = 'AND g.город = ?' if city != 'all' else ''
        params = [month_start.isoformat(), month_end.isoformat(), 'Остановлен']
        if city != 'all':
            params.append(city)
        cursor.execute(f'''
            SELECT g.город AS city, z.id_лифт AS lift_id, z.Номер_заявки AS ticket,
                   CONCAT_WS(', ', s.улица, d.номер, CONCAT('под. ', p.номер)) AS address,
                   z.Тип_лифта AS lift_type,
                   FROM_UNIXTIME(z.Дата_заявки, '%d.%m.%Y %H:%i') AS stopped_at,
                   FROM_UNIXTIME(z.Дата_запуска, '%d.%m.%Y %H:%i') AS restarted_at,
                   LEAST(COALESCE(z.Дата_запуска, limits.period_end), limits.period_end)
                       - GREATEST(z.Дата_заявки, limits.period_start) AS seconds,
                   COALESCE(z.Дата_запуска, UNIX_TIMESTAMP()) - z.Дата_заявки AS total_seconds
            FROM {table_name} z
            CROSS JOIN (
                SELECT UNIX_TIMESTAMP(?) AS period_start,
                       LEAST(UNIX_TIMESTAMP(?), UNIX_TIMESTAMP()) AS period_end
            ) AS limits
            JOIN goroda g ON z.id_город = g.id
            LEFT JOIN street s ON z.id_улица = s.id
            LEFT JOIN doma d ON z.id_дом = d.id
            LEFT JOIN padik p ON z.id_подъезд = p.id
            WHERE z.Причина = ? AND z.pc_id IS NOT NULL AND z.id_лифт IS NOT NULL
              AND LOWER(COALESCE(z.Комментарий, '')) NOT IN ('ложная', 'на момент')
              AND z.Дата_заявки >= limits.period_start
              AND z.Дата_заявки < limits.period_end
              AND COALESCE(z.Дата_запуска, UNIX_TIMESTAMP()) > z.Дата_заявки + 86400
              {city_filter}
            ORDER BY g.город, seconds DESC, z.id DESC
        ''', tuple(params))
        columns = [column[0] for column in cursor.description]
        stops = [dict(zip(columns, row)) for row in cursor.fetchall()]

    return render_template('_monthly_stops.html', cities=cities, city=city, stops=stops,
                           selected_month=month_start.month, selected_year=month_start.year,
                           current_month=current_month, months=MONTHS,
                           years=range(current_month.year, first_year - 1, -1))


@tester.route('/error', methods=['GET', 'POST'])
@login_required
def error():
    return render_template('error.html')



if __name__ == '__main__':
    serve(tester, host=f"{pc_host}", port=8080, threads=100)
    #tester.run(debug=True, host=f"{host}", port=8080, threaded=True)
