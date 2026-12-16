from flask import Flask, render_template, request, redirect, url_for, flash, session, jsonify, send_file, Response, stream_with_context
from sqlalchemy import create_engine, or_, and_
from sqlalchemy.orm import sessionmaker
from werkzeug.security import check_password_hash, generate_password_hash
import requests
import pandas as pd
import io
import datetime
import json
import threading
import time
from functools import wraps
from config import Config, get_local_now, fix_utf8_mojibake
from db_setup import User, Log, Base, Horario, Secao, Gerencia, GerenciaSecao, Situacao, Pessoa, AgendamentoComando, ComandoRecorrente, Setting, RelogioGrupo, INITIAL_CLOCK_GROUPS
from reportlab.lib import colors
from reportlab.lib.pagesizes import landscape, letter
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
import werkzeug.utils

# Import utility functions for comando
from utils_envio_comando import (
    fetch_cracha,
    unassociate_clocks,
    associate_clocks,
    schedule_commands,
    fetch_clocks,
    dismiss_employee,
    generate_pdf_report,
    generate_cabecalho_arquivo
)
from automacao_relogio import run_relogio_automation
from automacao_acesso import generate_acesso_csv, run_acesso_import, run_envio_credenciais_acesso
app = Flask(__name__)
app.config.from_object(Config)

# Tempo limite para requisições à API externa do Kairos
TIMEOUT = 60

# Database Setup
engine = create_engine(app.config['SQLALCHEMY_DATABASE_URI'])
Session = sessionmaker(bind=engine)

def get_db_session():
    return Session()

def _normalize_group_name(name):
    import unicodedata
    if not name:
        return ""
    s = unicodedata.normalize('NFKD', str(name)).encode('ASCII', 'ignore').decode('ASCII')
    return " ".join(s.upper().split())

def _ensure_relogio_grupo_ativo_column():
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            res = conn.execute(text(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME = 'relogio_grupos' AND COLUMN_NAME = 'ativo'"
            ))
            if res.scalar() == 0:
                conn.execute(text("ALTER TABLE relogio_grupos ADD ativo BIT NOT NULL DEFAULT 1"))
                conn.commit()
    except Exception as e:
        print(f"Aviso ao verificar coluna ativo em relogio_grupos: {e}")

_ensure_relogio_grupo_ativo_column()

def _ensure_horario_virada_column():
    try:
        from sqlalchemy import text
        with engine.connect() as conn:
            res = conn.execute(text(
                "SELECT COUNT(*) AS cnt FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_NAME = 'horarios' AND COLUMN_NAME = 'hora_inicio_fim_dia'"
            ))
            if res.scalar() == 0:
                conn.execute(text("ALTER TABLE horarios ADD hora_inicio_fim_dia VARCHAR(5) NOT NULL DEFAULT ('00:00')"))
                conn.commit()
    except Exception as e:
        print(f"Aviso ao verificar coluna hora_inicio_fim_dia em horarios: {e}")

_ensure_horario_virada_column()

def _parse_grupo_relogios(relogios_json):
    try:
        ids = json.loads(relogios_json)
        if isinstance(ids, list):
            return [int(x) for x in ids if str(x).isdigit() or isinstance(x, int)]
    except Exception:
        pass
    return []

def get_clock_groups(for_records=False, include_inactive=True):
    """
    Retorna o mapeamento dinâmico de grupos e seus respectivos IDs de relógios.
    Se for_records=True (para consultas de marcações/locais de ponto em app.py),
    garante a equivalência entre RelogioNumero (33, 34) e RelogioID de marcações (35, 36)
    referentes aos relógios 0171 e 0172 (PI SAO FELIX).
    Se include_inactive=False, omite grupos marcados como desativados (ativo=False).
    """
    db = get_db_session()
    try:
        grupos_db = db.query(RelogioGrupo).order_by(RelogioGrupo.id.asc()).all()
        if grupos_db:
            grupos = {}
            for g in grupos_db:
                is_ativo = True if getattr(g, 'ativo', True) is None else bool(g.ativo)
                if not include_inactive and not is_ativo:
                    continue
                grupos[g.nome] = _parse_grupo_relogios(g.relogios)
        else:
            grupos = {k: list(v) for k, v in INITIAL_CLOCK_GROUPS.items()}
    except Exception as e:
        print(f"Erro ao buscar grupos de relógios do DB: {e}")
        grupos = {k: list(v) for k, v in INITIAL_CLOCK_GROUPS.items()}
    finally:
        db.close()

    if for_records:
        # Particularidade Kairos para PI SAO FELIX:
        # No SearchClocks / Mapeamento, os relógios 0171 e 0172 possuem RelogioNumero 33 e 34,
        # porém na API de marcações (GetAppointmentsV2) eles retornam RelogioID 35 e 36.
        has_pi_sao_felix_clocks = False
        for g_nome, ids in list(grupos.items()):
            norm_nome = _normalize_group_name(g_nome)
            id_set = set(ids)
            if 33 in id_set or 35 in id_set:
                id_set.update([33, 35])
                has_pi_sao_felix_clocks = True
            if 34 in id_set or 36 in id_set:
                id_set.update([34, 36])
                has_pi_sao_felix_clocks = True
            if norm_nome in ("PI SAO FELIX", "P.I SAO FELIX", "PI-SAO FELIX"):
                id_set.update([33, 34, 35, 36])
                has_pi_sao_felix_clocks = True
            grupos[g_nome] = sorted(list(id_set))

        if include_inactive and not has_pi_sao_felix_clocks:
            grupos["PI SAO FELIX"] = [33, 34, 35, 36]
    else:
        # Para envio de comandos (ScheduleCommands), garante sempre os números reais (33 e 34)
        for g_nome, ids in list(grupos.items()):
            mapped = [33 if cid == 35 else 34 if cid == 36 else cid for cid in ids]
            grupos[g_nome] = list(dict.fromkeys(mapped))

    return grupos

def _expand_equivalent_clock_ids(ids):
    expanded = set()
    for x in ids:
        try:
            cid = int(x)
            expanded.add(cid)
            if cid in (33, 35):
                expanded.update([33, 35])
            elif cid in (34, 36):
                expanded.update([34, 36])
        except (ValueError, TypeError):
            pass
    return expanded

def get_disabled_clock_ids():
    """
    Retorna o conjunto de IDs de relógios que pertencem a grupos desativados
    e não pertencem a nenhum grupo ativo.
    """
    db = get_db_session()
    try:
        grupos_db = db.query(RelogioGrupo).all()
        if not grupos_db:
            return set()
        active_ids = set()
        inactive_ids = set()
        for g in grupos_db:
            ids = _parse_grupo_relogios(g.relogios)
            is_ativo = True if getattr(g, 'ativo', True) is None else bool(g.ativo)
            if is_ativo:
                active_ids.update(_expand_equivalent_clock_ids(ids))
            else:
                inactive_ids.update(_expand_equivalent_clock_ids(ids))
        return inactive_ids - active_ids
    except Exception as e:
        print(f"Erro ao buscar relógios de grupos desativados: {e}")
        return set()
    finally:
        db.close()

def filter_active_clock_ids(clock_ids):
    """
    Remove da lista os relógios pertencentes a grupos desativados,
    preservando a ordem e evitando duplicatas.
    """
    if not clock_ids:
        return []
    disabled = get_disabled_clock_ids()
    result = []
    for cid in clock_ids:
        try:
            cid_int = int(cid)
            if cid_int not in disabled:
                result.append(cid_int)
        except (ValueError, TypeError):
            pass
    return list(dict.fromkeys(result))

# Login Decorator
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'sucesso': False, 'mensagem': 'Sessão expirada. Por favor, faça login novamente.'}), 401
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

def permission_required(permission_name=None):
    def decorator(f):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            if 'user_id' not in session:
                if request.path.startswith('/api/'):
                    return jsonify({'sucesso': False, 'mensagem': 'Sessão expirada. Por favor, faça login novamente.'}), 401
                return redirect(url_for('login'))
                
            if session.get('is_admin'):
                return f(*args, **kwargs)
                
            if permission_name:
                permissions = get_menu_permissions()
                if not permissions.get(permission_name):
                    if request.path.startswith('/api/'):
                        return jsonify({'sucesso': False, 'mensagem': 'Acesso negado. Você não tem permissão para esta operação.'}), 403
                    flash('Acesso negado. Você não tem permissão para acessar esta página.', 'danger')
                    return redirect(url_for('home'))
                return f(*args, **kwargs)
                
            if request.path.startswith('/api/'):
                return jsonify({'sucesso': False, 'mensagem': 'Acesso negado. Requer privilégios de administrador.'}), 403
            flash('Acesso negado. Requer privilégios de administrador.', 'danger')
            return redirect(url_for('home'))
        return decorated_function
    return decorator

def log_action(action):
    db = get_db_session()
    try:
        user_id = session.get('user_id')
        username = session.get('username')
        new_log = Log(user_id=user_id, username=username, action=action)
        db.add(new_log)
        db.commit()
    except Exception as e:
        print(f"Error logging action: {e}")
    finally:
        db.close()

def enviar_email_log(recorrente_id, tipo, data_hora_str, log_filepath, destinatario_email):
    smtp_server = os.environ.get('SMTP_SERVER') or 'mixestec.com.br'
    try:
        smtp_port = int(os.environ.get('SMTP_PORT') or 465)
    except:
        smtp_port = 465
    smtp_user = os.environ.get('SMTP_USER') or 'form@mixestec.com.br'
    smtp_password = os.environ.get('SMTP_PASSWORD') or '8X5n9yqi!yer'
    smtp_sender = os.environ.get('SMTP_SENDER') or 'form@mixestec.com.br'
    
    if not destinatario_email:
        destinatario_email = [os.environ.get('SMTP_DEFAULT_RECIPIENT') or smtp_user]
    elif isinstance(destinatario_email, str):
        destinatario_email = [destinatario_email]
        
    tipos_nome = {
        'datahora': 'Envio de Data e Hora',
        'ponteiro': 'Reposição de Ponteiro',
        'desbloqueio_ferias': 'Desbloqueio de Férias',
        'bloqueio_ferias': 'Bloqueio de Férias',
        'bloqueio_ferias_acesso': 'Bloquear férias acesso II',
        'desbloqueio_ferias_acesso': 'Desbloquear férias acesso II',
        'envio_credenciais_acesso': 'Envio de Credenciais Acesso II',
        'bloqueio_desligamento': 'Bloqueio de desligamento',
        'verificacao_conclusao': 'Verificação de Conclusão de comando',
        'verificacao_envio_funcionario': 'Verificação de Envio de Funcionário',
        'verificacao_excluir_funcionario': 'Verificação de Excluir Funcionário'
    }
    tipo_bonito = tipos_nome.get(tipo, tipo)
    
    msg = MIMEMultipart('alternative')
    msg['Subject'] = f"Relatório de Execução: Recorrência #{recorrente_id} ({tipo_bonito})"
    msg['From'] = smtp_sender
    msg['To'] = ", ".join(destinatario_email)
    
    html_content = f"""
    <html>
    <head>
        <style>
            body {{
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
                color: #2d3748;
                background-color: #f7fafc;
                margin: 0;
                padding: 0;
            }}
            .container {{
                max-width: 600px;
                margin: 30px auto;
                background: #ffffff;
                border-radius: 8px;
                box-shadow: 0 4px 12px rgba(0, 0, 0, 0.05);
                overflow: hidden;
                border: 1px solid #e2e8f0;
            }}
            .header {{
                background-color: #2b6cb0;
                color: #ffffff;
                padding: 30px 20px;
                text-align: center;
            }}
            .header h1 {{
                margin: 0;
                font-size: 24px;
                font-weight: 600;
            }}
            .content {{
                padding: 30px 20px;
                line-height: 1.6;
            }}
            .meta-table {{
                width: 100%;
                border-collapse: collapse;
                margin: 20px 0;
            }}
            .meta-table td {{
                padding: 10px;
                border-bottom: 1px solid #edf2f7;
            }}
            .meta-table td.label {{
                font-weight: bold;
                color: #4a5568;
                width: 35%;
            }}
            .footer {{
                background-color: #f7fafc;
                text-align: center;
                padding: 20px;
                font-size: 12px;
                color: #a0aec0;
                border-top: 1px solid #edf2f7;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>Relatório de Execução de Comando</h1>
            </div>
            <div class="content">
                <p>Olá,</p>
                <p>O comando recorrente agendado foi executado e concluído pelo sistema automático. Veja os detalhes abaixo:</p>
                
                <table class="meta-table">
                    <tr>
                        <td class="label">ID da Recorrência:</td>
                        <td>#{recorrente_id}</td>
                    </tr>
                    <tr>
                        <td class="label">Tipo de Comando:</td>
                        <td><strong>{tipo_bonito}</strong></td>
                    </tr>
                    <tr>
                        <td class="label">Data/Hora Execução:</td>
                        <td>{data_hora_str}</td>
                    </tr>
                    <tr>
                        <td class="label">Status:</td>
                        <td><span style="color: #38a169; font-weight: bold;">Finalizado</span></td>
                    </tr>
                </table>
                
                <p>O arquivo de log completo da execução foi anexado a este e-mail para sua referência e análise.</p>
            </div>
            <div class="footer">
                Este e-mail foi gerado automaticamente pelo Sistema de Relatórios Kairos CPRT.<br>
                Não responda a este e-mail.
            </div>
        </div>
    </body>
    </html>
    """
    
    part_html = MIMEText(html_content, 'html')
    msg.attach(part_html)
    
    if log_filepath and os.path.exists(log_filepath):
        try:
            with open(log_filepath, 'rb') as f_attachment:
                part = MIMEBase('application', 'octet-stream')
                part.set_payload(f_attachment.read())
                encoders.encode_base64(part)
                part.add_header(
                    'Content-Disposition',
                    f'attachment; filename={os.path.basename(log_filepath)}'
                )
                msg.attach(part)
        except Exception as att_err:
            print(f"[EMAIL SMTPLIB] Erro ao anexar arquivo de log: {att_err}")
            
    try:
        server = smtplib.SMTP_SSL(smtp_server, smtp_port)
        server.login(smtp_user, smtp_password)
        server.sendmail(smtp_sender, destinatario_email, msg.as_string())
        server.quit()
        print(f"[EMAIL SMTPLIB] E-mail enviado com sucesso para {', '.join(destinatario_email)}.")
        return True
    except Exception as smtp_err:
        print(f"[EMAIL SMTPLIB] Falha ao enviar e-mail via SMTP SSL: {smtp_err}")
        return False

@app.route('/')
def index():
    if 'user_id' in session:
        return redirect(url_for('home'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        email = request.form['email']
        password = request.form['password']
        
        db = get_db_session()
        user = db.query(User).filter_by(email=email).first()
        if user and check_password_hash(user.password_hash, password):
            if user.menu_permissions is None or not user.menu_permissions.strip():
                user.menu_permissions = json.dumps({
                    'admin_users': False,
                    'admin_locais_ponto': False,
                    'envio_comando': False,
                    'hora_extra_acumulada': False,
                    'cadastros': False,
                    'intersticio': False,
                    'exportar_csv': False,
                    'extrato_consignado': False,
                    'espelho_manual': False
                })
                db.commit()
            session['user_id'] = user.id
            session['username'] = user.username # Keep for legacy or display
            session['full_name'] = user.full_name
            session['is_admin'] = user.is_admin
            session['must_change_password'] = user.must_change_password
            
            db.close()
            log_action('Login realizado com sucesso')
            
            if user.must_change_password:
                return redirect(url_for('change_password'))
                
            return redirect(url_for('home'))
        else:
            db.close()
            flash('Email ou senha inválidos', 'danger')
            
    return render_template('login.html')

@app.route('/change_password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        new_password = request.form['new_password']
        confirm_password = request.form['confirm_password']
        
        if new_password != confirm_password:
            flash('As senhas não conferem.', 'danger')
            return render_template('change_password.html')
            
        db = get_db_session()
        user = db.query(User).get(session['user_id'])
        
        if user:
            user.password_hash = generate_password_hash(new_password)
            user.must_change_password = False
            db.commit()
            
            session['must_change_password'] = False
            log_action('Senha alterada com sucesso')
            flash('Senha alterada com sucesso.', 'success')
            db.close()
            return redirect(url_for('home'))
        
        db.close()
        
    return render_template('change_password.html')

@app.before_request
def check_password_change_required():
    if 'user_id' in session and session.get('must_change_password'):
        if request.endpoint not in ['change_password', 'logout', 'static']:
            return redirect(url_for('change_password'))

@app.route('/logout')
def logout():
    log_action('Logout realizado')
    session.clear()
    return redirect(url_for('login'))

def get_menu_permissions():
    if session.get('is_admin'):
        # Admins have all permissions
        return {
            "admin_users": True,
            "mapeamento_relogios": True,
            "admin_locais_ponto": True,
            "envio_comando": True,
            "hora_extra_acumulada": True,
            "cadastros": True,
            "intersticio": True,
            "exportar_csv": True,
            "extrato_consignado": True,
            "espelho_manual": True
        }
    db = get_db_session()
    user = db.query(User).get(session.get('user_id'))
    db.close()
    if user and user.menu_permissions:
        return json.loads(user.menu_permissions)
    return {}

@app.route('/home')
@login_required
def home():
    log_action('Acessou menu Home')
    permissions = get_menu_permissions()
    return render_template('home.html', is_admin=session.get('is_admin'), permissions=permissions)

@app.route('/marcacoes')
@login_required
def marcacoes():
    log_action('Acessou menu Marcações')
    locations = sorted(get_clock_groups().keys())
    permissions = get_menu_permissions()
    current_date = get_local_now().strftime('%Y-%m-%d')
    db = get_db_session()
    try:
        horarios = db.query(Horario).order_by(Horario.codigo).all()
    finally:
        db.close()
    return render_template(
        'marcacoes.html',
        is_admin=session.get('is_admin'),
        locations=locations,
        horarios=horarios,
        permissions=permissions,
        current_date=current_date
    )

# --- User Management (Admin Only) ---

@app.route('/admin/create_user', methods=['POST'])
@permission_required('admin_users')
def create_user():
    email = request.form['email']
    username = request.form.get('username')
    full_name = request.form.get('full_name')
    password = request.form['password']
    is_admin = 'is_admin' in request.form

    if not username:
        username = email.split('@')[0]
    
    db = get_db_session()
    
    # Check if email exists
    if db.query(User).filter_by(email=email).first():
        flash('Email já cadastrado.', 'danger')
        db.close()
        return redirect(url_for('admin_users'))

    # Check if username exists
    if db.query(User).filter_by(username=username).first():
        flash('User Name (Login) já cadastrado.', 'danger')
        db.close()
        return redirect(url_for('admin_users'))
    
    hashed_password = generate_password_hash(password)
    new_user = User(
        username=username, 
        email=email,
        full_name=full_name,
        password_hash=hashed_password, 
        is_admin=is_admin,
        must_change_password=True
    )
    db.add(new_user)
    db.commit()
    db.close()
    
    log_action(f'Criou usuário: {email}')
    flash(f'Usuário {full_name} ({email}) criado com sucesso.', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/update_permissions/<int:user_id>', methods=['POST'])
@permission_required('admin_users')
def update_permissions(user_id):
    permissions = {
        'admin_users': 'admin_users' in request.form,
        'mapeamento_relogios': 'mapeamento_relogios' in request.form,
        'admin_locais_ponto': 'admin_locais_ponto' in request.form,
        'envio_comando': 'envio_comando' in request.form,
        'hora_extra_acumulada': 'hora_extra_acumulada' in request.form,
        'cadastros': 'cadastros' in request.form,
        'intersticio': 'intersticio' in request.form,
        'exportar_csv': 'exportar_csv' in request.form,
        'extrato_consignado': 'extrato_consignado' in request.form,
        'espelho_manual': 'espelho_manual' in request.form
    }
    is_admin = 'is_admin' in request.form
    db = get_db_session()
    user = db.query(User).get(user_id)
    if user:
        if user.username != 'admin':
            user.is_admin = is_admin
        user.menu_permissions = json.dumps(permissions)
        db.commit()
        log_action(f'Atualizou permissões de menu para usuário: {user.username}')
        flash(f'Permissões de {user.username} atualizadas.', 'success')
    db.close()
    return redirect(url_for('admin_users'))

@app.route('/admin/reset_password', methods=['POST'])
@permission_required('admin_users')
def reset_password():
    username = request.form['username']
    new_password = request.form['new_password']
    
    db = get_db_session()
    user = db.query(User).filter_by(username=username).first()
    
    if not user:
        flash('Usuário não encontrado.', 'danger')
        db.close()
        return redirect(url_for('admin_users'))
    
    user.password_hash = generate_password_hash(new_password)
    user.must_change_password = True
    db.commit()
    db.close()
    
    log_action(f'Resetou a senha para o usuário: {username}')
    flash(f'Senha para {username} resetada com sucesso.', 'success')
    return redirect(url_for('admin_users'))

@app.route('/admin/users')
@permission_required('admin_users')
def admin_users():
    log_action('Acessou menu de Usuários')
    db = get_db_session()
    users = db.query(User).all()
    db.close()
    permissions = get_menu_permissions()
    # For each user, load their permissions
    user_permissions = {}
    for user in users:
        if user.menu_permissions:
            user_permissions[user.id] = json.loads(user.menu_permissions)
        else:
            user_permissions[user.id] = {}
    return render_template('admin_users.html', users=users, is_admin=session.get('is_admin'), permissions=permissions, user_permissions=user_permissions)

@app.route('/admin/mapeamento_relogios')
@app.route('/mapeamento_relogios')
@permission_required('mapeamento_relogios')
def mapeamento_relogios():
    log_action('Acessou menu de Mapeamento de Relógios')
    permissions = get_menu_permissions()
    return render_template('mapeamento_relogios.html', is_admin=session.get('is_admin'), permissions=permissions)

@app.route('/api/mapeamento_relogios/dados', methods=['GET'])
@permission_required('mapeamento_relogios')
def api_mapeamento_relogios_dados():
    db = get_db_session()
    try:
        # Busca relógios direto da API do Kairos (SearchClocks)
        relogios_kairos = fetch_clocks()

        # Busca grupos cadastrados no banco
        grupos_db = db.query(RelogioGrupo).order_by(RelogioGrupo.id.asc()).all()

        grupos_list = []
        for g in grupos_db:
            try:
                ids = json.loads(g.relogios)
                if isinstance(ids, list):
                    ids = [int(x) for x in ids if str(x).isdigit() or isinstance(x, int)]
                else:
                    ids = []
            except Exception:
                ids = []
            grupos_list.append({
                'id': g.id,
                'nome': g.nome,
                'relogios': ids,
                'ativo': True if getattr(g, 'ativo', True) is None else bool(g.ativo)
            })

        return jsonify({
            'sucesso': True,
            'grupos': grupos_list,
            'relogios_kairos': relogios_kairos
        })
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao carregar dados: {str(e)}'}), 500
    finally:
        db.close()

@app.route('/api/mapeamento_relogios/salvar_tudo', methods=['POST'])
@permission_required('mapeamento_relogios')
def api_mapeamento_relogios_salvar_tudo():
    try:
        data = request.json
        grupos_data = data.get('grupos', [])
        if not isinstance(grupos_data, list):
            return jsonify({'sucesso': False, 'mensagem': 'Formato inválido de grupos.'}), 400

        # Obter relógios válidos da API Kairos
        relogios_kairos = fetch_clocks()
        valid_clock_ids = set()
        for r in relogios_kairos:
            num = r.get('RelogioNumero')
            if num is not None:
                valid_clock_ids.add(int(num))

        # Validar relógios
        for g in grupos_data:
            nome = str(g.get('nome', '')).strip()
            if not nome:
                return jsonify({'sucesso': False, 'mensagem': 'O nome do grupo não pode ficar vazio.'}), 400
            
            ids = g.get('relogios', [])
            for rid in ids:
                try:
                    rid_int = int(rid)
                    if valid_clock_ids and rid_int not in valid_clock_ids:
                        return jsonify({
                            'sucesso': False, 
                            'mensagem': f"O relógio ID {rid_int} não existe na lista oficial do Kairos (SearchClocks) e não pode ser configurado."
                        }), 400
                except (ValueError, TypeError):
                    return jsonify({'sucesso': False, 'mensagem': f"ID de relógio inválido: {rid}"}), 400

        db = get_db_session()
        try:
            ids_enviados = [g['id'] for g in grupos_data if g.get('id')]
            
            # Deletar grupos que foram removidos
            if ids_enviados:
                db.query(RelogioGrupo).filter(~RelogioGrupo.id.in_(ids_enviados)).delete(synchronize_session=False)
            else:
                db.query(RelogioGrupo).delete(synchronize_session=False)

            for g in grupos_data:
                gid = g.get('id')
                nome = str(g.get('nome', '')).strip()
                ids = [int(x) for x in g.get('relogios', [])]
                
                if gid:
                    grupo_existente = db.query(RelogioGrupo).get(gid)
                    if grupo_existente:
                        grupo_existente.nome = nome
                        grupo_existente.relogios = json.dumps(ids)
                        grupo_existente.updated_at = datetime.datetime.utcnow()
                    else:
                        novo_g = RelogioGrupo(nome=nome, relogios=json.dumps(ids))
                        db.add(novo_g)
                else:
                    novo_g = RelogioGrupo(nome=nome, relogios=json.dumps(ids))
                    db.add(novo_g)

            db.commit()
            log_action('Atualizou o mapeamento de relógios e grupos')
            return jsonify({'sucesso': True, 'mensagem': 'Mapeamento de relógios salvo com sucesso!'})
        except Exception as err:
            db.rollback()
            return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar no banco: {str(err)}'}), 500
        finally:
            db.close()
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/mapeamento_relogios/grupo/salvar', methods=['POST'])
@permission_required('mapeamento_relogios')
def api_mapeamento_relogios_grupo_salvar():
    try:
        data = request.json
        gid = data.get('id')
        nome = str(data.get('nome', '')).strip()
        ids = data.get('relogios', [])

        if not nome:
            return jsonify({'sucesso': False, 'mensagem': 'Nome do grupo é obrigatório.'}), 400

        # Validar relógios com a API do Kairos
        relogios_kairos = fetch_clocks()
        valid_clock_ids = set()
        for r in relogios_kairos:
            num = r.get('RelogioNumero')
            if num is not None:
                valid_clock_ids.add(int(num))

        ids_limpos = []
        for rid in ids:
            try:
                rid_int = int(rid)
                if valid_clock_ids and rid_int not in valid_clock_ids:
                    return jsonify({
                        'sucesso': False, 
                        'mensagem': f"O relógio ID {rid_int} não existe no Kairos e não pode ser configurado."
                    }), 400
                ids_limpos.append(rid_int)
            except (ValueError, TypeError):
                return jsonify({'sucesso': False, 'mensagem': f"ID inválido: {rid}"}), 400

        db = get_db_session()
        try:
            if gid:
                grupo = db.query(RelogioGrupo).get(gid)
                if not grupo:
                    return jsonify({'sucesso': False, 'mensagem': 'Grupo não encontrado.'}), 404
                
                duplicado = db.query(RelogioGrupo).filter(RelogioGrupo.nome == nome, RelogioGrupo.id != gid).first()
                if duplicado:
                    return jsonify({'sucesso': False, 'mensagem': f"Já existe um grupo com o nome '{nome}'."}), 400

                grupo.nome = nome
                grupo.relogios = json.dumps(ids_limpos)
                grupo.updated_at = datetime.datetime.utcnow()
                db.commit()
                log_action(f"Editou grupo de relógios '{nome}' (#{gid})")
                return jsonify({'sucesso': True, 'mensagem': f"Grupo '{nome}' atualizado com sucesso!", 'grupo': {'id': grupo.id, 'nome': grupo.nome, 'relogios': ids_limpos}})
            else:
                duplicado = db.query(RelogioGrupo).filter_by(nome=nome).first()
                if duplicado:
                    return jsonify({'sucesso': False, 'mensagem': f"Já existe um grupo com o nome '{nome}'."}), 400

                novo_grupo = RelogioGrupo(nome=nome, relogios=json.dumps(ids_limpos))
                db.add(novo_grupo)
                db.commit()
                log_action(f"Criou grupo de relógios '{nome}' (#{novo_grupo.id})")
                return jsonify({'sucesso': True, 'mensagem': f"Grupo '{nome}' criado com sucesso!", 'grupo': {'id': novo_grupo.id, 'nome': novo_grupo.nome, 'relogios': ids_limpos}})
        finally:
            db.close()
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar grupo: {str(e)}'}), 500

@app.route('/api/mapeamento_relogios/grupo/toggle_ativo/<int:grupo_id>', methods=['POST'])
@permission_required('mapeamento_relogios')
def api_mapeamento_relogios_grupo_toggle_ativo(grupo_id):
    db = get_db_session()
    try:
        grupo = db.query(RelogioGrupo).get(grupo_id)
        if not grupo:
            return jsonify({'sucesso': False, 'mensagem': 'Grupo não encontrado.'}), 404

        atual = True if getattr(grupo, 'ativo', True) is None else bool(grupo.ativo)
        novo_status = not atual
        grupo.ativo = novo_status
        grupo.updated_at = datetime.datetime.utcnow()
        db.commit()

        acao_texto = "Ativou" if novo_status else "Desativou"
        log_action(f"{acao_texto} grupo de relógios '{grupo.nome}' (#{grupo_id})")
        msg = f"Grupo '{grupo.nome}' {'ativado' if novo_status else 'desativado'} com sucesso."
        return jsonify({
            'sucesso': True,
            'ativo': novo_status,
            'mensagem': msg
        })
    except Exception as e:
        db.rollback()
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao alterar status do grupo: {str(e)}'}), 500
    finally:
        db.close()

@app.route('/api/mapeamento_relogios/grupo/excluir/<int:grupo_id>', methods=['POST'])
@permission_required('mapeamento_relogios')
def api_mapeamento_relogios_grupo_excluir(grupo_id):
    db = get_db_session()
    try:
        grupo = db.query(RelogioGrupo).get(grupo_id)
        if not grupo:
            return jsonify({'sucesso': False, 'mensagem': 'Grupo não encontrado.'}), 404

        nome = grupo.nome
        db.delete(grupo)
        db.commit()
        log_action(f"Excluiu grupo de relógios '{nome}' (#{grupo_id})")
        return jsonify({'sucesso': True, 'mensagem': f"Grupo '{nome}' excluído com sucesso."})
    except Exception as e:
        db.rollback()
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao excluir grupo: {str(e)}'}), 500
    finally:
        db.close()

@app.route('/admin/locais_ponto')
@permission_required('admin_locais_ponto')
def admin_locais_ponto():
    log_action('Acessou menu de Consulta Locais de Ponto')
    permissions = get_menu_permissions()
    return render_template('admin_locais_ponto.html', is_admin=session.get('is_admin'), permissions=permissions)

@app.route('/admin/envio_comando')
@permission_required('envio_comando')
def envio_comando():
    log_action('Acessou menu de Envio de Comandos')
    permissions = get_menu_permissions()
    return render_template('envio_comando.html', is_admin=session.get('is_admin'), permissions=permissions, grupos_relogios=get_clock_groups(for_records=False, include_inactive=False))

@app.route('/admin/agendamento_comandos')
@app.route('/agendamento_comandos')
@permission_required('envio_comando')
def agendamento_comandos():
    log_action('Acessou menu de Agendamento de Comandos')
    permissions = get_menu_permissions()
    return render_template('agendamento_comandos.html', is_admin=session.get('is_admin'), permissions=permissions, grupos_relogios=get_clock_groups(for_records=False, include_inactive=False))

@app.route('/admin/comandos_agendados')
@app.route('/comandos_agendados')
@permission_required('envio_comando')
def comandos_agendados():
    log_action('Acessou menu de Lista de Comandos Agendados')
    permissions = get_menu_permissions()
    current_date = get_local_now().strftime('%Y-%m-%d')
    return render_template('comandos_agendados.html', is_admin=session.get('is_admin'), permissions=permissions, current_date=current_date)

@app.route('/admin/comandos_recorrentes')
@app.route('/comandos_recorrentes')
@login_required
@permission_required('envio_comando')
def comandos_recorrentes():
    log_action('Acessou menu de Comandos Recorrentes')
    db = get_db_session()
    comandos = db.query(ComandoRecorrente).order_by(ComandoRecorrente.id.desc()).all()
    db.close()
    permissions = get_menu_permissions()
    return render_template('comandos_recorrentes.html', comandos=comandos, is_admin=session.get('is_admin'), permissions=permissions)

@app.route('/admin/comandos_recorrentes/criar', methods=['POST'])
@login_required
@permission_required('envio_comando')
def criar_comando_recorrente():
    try:
        tipo = request.form.get('tipo')  # 'datahora' ou 'ponteiro'
        data_inicio_str = request.form.get('data_inicio')  # 'YYYY-MM-DD'
        hora_execucao = request.form.get('hora_execucao')  # 'HH:MM'
        enviar_email = 'enviar_email' in request.form
        emails_destino = request.form.get('emails_destino', '').strip() if enviar_email else None
        
        if not tipo or not data_inicio_str or not hora_execucao:
            flash('Preencha todos os campos obrigatórios.', 'danger')
            return redirect(url_for('comandos_recorrentes'))
            
        data_inicio = datetime.datetime.strptime(data_inicio_str, '%Y-%m-%d')

        frequencia = request.form.get('frequencia', 'diario')
        dias_semana_list = request.form.getlist('dias_semana')
        dias_semana_str = ",".join(dias_semana_list) if (frequencia == 'semanal' and dias_semana_list) else None
        
        if frequencia == 'semanal' and not dias_semana_str:
            flash('Selecione pelo menos um dia da semana para a recorrência semanal.', 'danger')
            return redirect(url_for('comandos_recorrentes'))

        db = get_db_session()
        novo = ComandoRecorrente(
            usuario=session.get('username', 'Admin'),
            tipo=tipo,
            data_inicio=data_inicio,
            hora_execucao=hora_execucao,
            frequencia=frequencia,
            dias_semana=dias_semana_str,
            enviar_email=enviar_email,
            emails_destino=emails_destino
        )
        db.add(novo)
        db.commit()
        log_action(f"Cadastrou comando recorrente de {tipo} iniciando em {data_inicio_str} às {hora_execucao}")
        db.close()
        flash('Comando recorrente cadastrado com sucesso!', 'success')
    except Exception as e:
        flash(f'Erro ao cadastrar comando recorrente: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))

@app.route('/admin/comandos_recorrentes/excluir/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def excluir_comando_recorrente(id):
    try:
        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        if comando:
            db.delete(comando)
            db.commit()
            log_action(f"Excluiu comando recorrente #{id} ({comando.tipo})")
            flash('Comando recorrente excluído com sucesso.', 'success')
        else:
            flash('Comando recorrente não encontrado.', 'danger')
        db.close()
    except Exception as e:
        flash(f'Erro ao excluir comando recorrente: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))

@app.route('/admin/comandos_recorrentes/toggle_email/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def toggle_email_comando_recorrente(id):
    try:
        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        if comando:
            comando.enviar_email = not comando.enviar_email
            db.commit()
            status_str = "ativado" if comando.enviar_email else "desativado"
            log_action(f"Alterou envio de e-mail do comando recorrente #{id} para {comando.enviar_email}")
            flash(f'Envio de e-mail para o comando #{id} {status_str} com sucesso!', 'success')
        else:
            flash('Comando recorrente não encontrado.', 'danger')
        db.close()
    except Exception as e:
        flash(f'Erro ao alterar opção de e-mail: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))

@app.route('/admin/comandos_recorrentes/editar_emails/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def editar_emails_comando_recorrente(id):
    try:
        emails_destino = request.form.get('emails_destino', '').strip()
        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        if comando:
            comando.emails_destino = emails_destino
            db.commit()
            log_action(f"Alterou e-mails de destino do comando recorrente #{id}")
            flash(f'E-mails de destino para o comando #{id} atualizados com sucesso!', 'success')
        else:
            flash('Comando recorrente não encontrado.', 'danger')
        db.close()
    except Exception as e:
        flash(f'Erro ao atualizar e-mails: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))

@app.route('/admin/comandos_recorrentes/editar_frequencia/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def editar_frequencia_comando_recorrente(id):
    try:
        frequencia = request.form.get('frequencia', 'diario')
        dias_semana_list = request.form.getlist('dias_semana')
        dias_semana_str = ",".join(dias_semana_list) if (frequencia == 'semanal' and dias_semana_list) else None
        
        if frequencia == 'semanal' and not dias_semana_str:
            flash('Selecione pelo menos um dia da semana para a recorrência semanal.', 'danger')
            return redirect(url_for('comandos_recorrentes'))

        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        if comando:
            comando.frequencia = frequencia
            comando.dias_semana = dias_semana_str
            db.commit()
            log_action(f"Alterou frequência do comando recorrente #{id} para {frequencia} ({dias_semana_str})")
            flash(f'Frequência do comando recorrente #{id} atualizada com sucesso!', 'success')
        else:
            flash('Comando recorrente não encontrado.', 'danger')
        db.close()
    except Exception as e:
        flash(f'Erro ao alterar frequência do comando: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))

@app.route('/admin/comandos_recorrentes/editar/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def editar_comando_recorrente(id):
    try:
        hora_execucao = request.form.get('hora_execucao')
        frequencia = request.form.get('frequencia', 'diario')
        dias_semana_list = request.form.getlist('dias_semana')
        dias_semana_str = ",".join(dias_semana_list) if (frequencia == 'semanal' and dias_semana_list) else None
        enviar_email = 'enviar_email' in request.form
        emails_destino = request.form.get('emails_destino', '').strip() if enviar_email else None
        
        if not hora_execucao:
            flash('Informe a hora da execução.', 'danger')
            return redirect(url_for('comandos_recorrentes'))
            
        if frequencia == 'semanal' and not dias_semana_str:
            flash('Selecione pelo menos um dia da semana para a recorrência semanal.', 'danger')
            return redirect(url_for('comandos_recorrentes'))

        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        if comando:
            comando.hora_execucao = hora_execucao
            comando.frequencia = frequencia
            comando.dias_semana = dias_semana_str
            comando.enviar_email = enviar_email
            comando.emails_destino = emails_destino
            db.commit()
            log_action(f"Atualizou comando recorrente #{id} (Hora: {hora_execucao}, Freq: {frequencia}, Email: {enviar_email})")
            flash(f'Comando recorrente #{id} atualizado com sucesso!', 'success')
        else:
            flash('Comando recorrente não encontrado.', 'danger')
        db.close()
    except Exception as e:
        flash(f'Erro ao atualizar comando recorrente: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))


@app.route('/admin/comandos_recorrentes/executar/<int:id>', methods=['POST'])
@login_required
@permission_required('envio_comando')
def executar_comando_recorrente_imediato(id):
    try:
        db = get_db_session()
        comando = db.query(ComandoRecorrente).get(id)
        db.close()
        
        if not comando:
            flash('Comando recorrente não encontrado.', 'danger')
            return redirect(url_for('comandos_recorrentes'))
            
        user_name = session.get('username', 'Admin')
        
        # Dispara a execução do comando recorrente em thread em segundo plano
        thread = threading.Thread(
            target=execute_recurrent_command,
            args=(id, f"{user_name} (Manual)"),
            daemon=True
        )
        thread.start()
        
        log_action(f"Solicitou execução imediata do comando recorrente #{id} ({comando.tipo})")
        flash(f'Execução imediata do comando recorrente #{id} foi iniciada em segundo plano! O log será atualizado assim que for concluído.', 'success')
    except Exception as e:
        flash(f'Erro ao solicitar execução do comando recorrente: {str(e)}', 'danger')
        
    return redirect(url_for('comandos_recorrentes'))


@app.route('/hora_extra_acumulada')
@permission_required('hora_extra_acumulada')
def hora_extra_acumulada():
    permissions = get_menu_permissions()
    log_action('Acessou menu de Hora Extra Acumulada')
    return render_template('hora_extra_acumulada.html', is_admin=session.get('is_admin'), permissions=permissions)

@app.route('/exportar_csv')
@permission_required('exportar_csv')
def exportar_csv():
    log_action('Acessou menu de Exportação CSV')
    locations = sorted(get_clock_groups().keys())
    permissions = get_menu_permissions()
    current_date = get_local_now().strftime('%Y-%m-%d')
    return render_template(
        'exportar_csv.html',
        is_admin=session.get('is_admin'),
        locations=locations,
        permissions=permissions,
        current_date=current_date
    )

@app.route('/espelho_manual')
@login_required
@permission_required('espelho_manual')
def espelho_manual():
    log_action('Acessou menu Espelho Manual')
    locations = sorted(get_clock_groups().keys())
    permissions = get_menu_permissions()
    current_date = get_local_now().strftime('%Y-%m-%d')
    db = get_db_session()
    try:
        horarios = db.query(Horario).order_by(Horario.codigo).all()
    finally:
        db.close()
    return render_template(
        'espelho_manual.html',
        is_admin=session.get('is_admin'),
        locations=locations,
        horarios=horarios,
        permissions=permissions,
        current_date=current_date
    )

@app.route('/api/espelho_manual/pesquisar', methods=['POST'])
@login_required
@permission_required('espelho_manual')
def api_espelho_manual_pesquisar():
    import espelho_manual_service as ems

    data = request.json or {}
    start_date = data.get('start_date')
    end_date = data.get('end_date')
    selected_locations = data.get('locais')
    selected_horarios = data.get('horarios')
    req_matricula = (data.get('matricula') or '').strip()

    if not start_date or not end_date:
        return jsonify({'error': 'Datas de início e fim são obrigatórias'}), 400

    def _clean_date(d_str):
        parts = d_str.split('-')
        if len(parts) == 3 and len(parts[2]) > 4:
            parts[2] = parts[2][:4]
            return "-".join(parts)
        return d_str

    start_date = _clean_date(start_date)
    end_date = _clean_date(end_date)

    try:
        d1 = datetime.datetime.strptime(start_date, "%d-%m-%Y")
        d2 = datetime.datetime.strptime(end_date, "%d-%m-%Y")
        if d1 > d2:
            return jsonify({'error': 'A data de início não pode ser maior que a data fim.'}), 400
        days_diff = (d2 - d1).days
    except ValueError:
        return jsonify({'error': 'Formato de data inválido. Use o calendário.'}), 400

    if req_matricula:
        if days_diff > 365:
            return jsonify({'error': 'Para consulta individual, o intervalo máximo é de 365 dias'}), 400
    else:
        if days_diff > 31:
            return jsonify({'error': 'Para consulta geral, o intervalo máximo é de 31 dias'}), 400

    # Buscar até D+1 na API para capturar saídas da madrugada do último dia filtrado
    end_date_api = (d2 + datetime.timedelta(days=1)).strftime("%d-%m-%Y")

    all_records = []
    page = 1
    total_pages = 1
    try:
        while page <= total_pages:
            payload = {
                "DataInicio": start_date,
                "DataFim": end_date_api,
                "CalculoNaoAtualizado": "true",
                "Pagina": page,
                "ResponseType": "AS400V1"
            }
            if req_matricula:
                try:
                    payload["CrachasPessoa"] = [int(req_matricula)]
                except ValueError:
                    return jsonify({'error': 'Matrícula deve ser um número'}), 400
            else:
                payload["IdsPessoa"] = [0]

            response = requests.post(
                app.config['KAIROS_API_URL'],
                json=payload,
                headers=app.config['KAIROS_HEADERS'],
                timeout=TIMEOUT
            )
            if response.status_code != 200:
                return jsonify({'error': 'Erro ao consultar API Kairos'}), 500

            resp_json = response.json()
            if not resp_json.get('Sucesso'):
                return jsonify({'error': resp_json.get('Mensagem', 'Erro desconhecido na API')}), 500

            if 'Obj' in resp_json:
                all_records.extend(resp_json['Obj'])

            total_pages = resp_json.get('TotalPagina', 1)
            page += 1

        employees_info = {}
        if req_matricula:
            try:
                p_response = requests.post(
                    app.config['KAIROS_SEARCH_PEOPLE_URL'],
                    json={"Cracha": int(req_matricula)},
                    headers=app.config['KAIROS_HEADERS'],
                    timeout=TIMEOUT
                )
                if p_response.status_code == 200:
                    p_data = p_response.json()
                    if p_data.get('Sucesso') and p_data.get('Obj'):
                        person_obj = p_data['Obj'][0]
                        found_name = person_obj.get('Nome', '')
                        found_cracha = person_obj.get('Cracha', '')
                        for r in all_records:
                            employees_info[str(r.get('Matricula'))] = {
                                'Nome': found_name,
                                'Cracha': found_cracha
                            }
            except Exception as e:
                print(f"Erro ao buscar nome da matrícula {req_matricula}: {e}")
        else:
            employees_info = fetch_all_employees_map()

        db = get_db_session()
        try:
            horarios_db = {
                h.codigo: (h.descricao, h.hora_inicio_fim_dia or '00:00')
                for h in db.query(Horario).all()
            }
            pessoas_db = db.query(Pessoa.chapa, Pessoa.nome, Pessoa.horario_codigo).all()
        finally:
            db.close()

        pessoas_by_chapa = {}
        pessoas_by_nome = {}
        for p in pessoas_db:
            if p.chapa:
                chapa_str = str(p.chapa).strip()
                pessoas_by_chapa[chapa_str] = p.horario_codigo
                pessoas_by_chapa[chapa_str.lstrip('0')] = p.horario_codigo
                try:
                    pessoas_by_chapa[str(int(chapa_str))] = p.horario_codigo
                except ValueError:
                    pass
            if p.nome:
                pessoas_by_nome[p.nome.strip().upper()] = p.horario_codigo

        clock_groups = get_clock_groups(for_records=True)
        registros_filtrados = []

        for r in all_records:
            mat = r.get('Matricula')
            str_mat = str(mat)

            emp_data = employees_info.get(str_mat, {})
            nome = emp_data.get('Nome', '')
            display_matricula = emp_data.get('Cracha', mat)

            relogio_id = r.get('RelogioID')
            local = get_location_by_clock_id(
                relogio_id,
                clock_groups=clock_groups,
                numero_serie_rep=r.get('NumeroSerieRep')
            )

            if selected_locations is not None:
                if 'Todos' not in selected_locations and local not in selected_locations:
                    continue

            horario_cod = None
            str_display = str(display_matricula).strip() if display_matricula is not None else ''
            for key_to_try in [str_display, str_display.lstrip('0'), str_mat.strip(), str_mat.strip().lstrip('0')]:
                if key_to_try and key_to_try in pessoas_by_chapa:
                    horario_cod = pessoas_by_chapa[key_to_try]
                    break
            if not horario_cod and nome:
                horario_cod = pessoas_by_nome.get(nome.strip().upper())

            if selected_horarios is not None and 'Todos' not in selected_horarios:
                target_cod = horario_cod if horario_cod else '__SEM_HORARIO__'
                if target_cod not in selected_horarios and (horario_cod is None or horario_cod not in selected_horarios):
                    continue

            horario_info = horarios_db.get(horario_cod) if horario_cod else None
            horario_desc = horario_info[0] if horario_info else ''
            hora_virada = horario_info[1] if horario_info else '00:00'
            horario_label = horario_desc if horario_desc else (horario_cod if horario_cod else 'Não associado')

            registros_filtrados.append({
                'Matricula': display_matricula,
                'Nome': nome,
                'Horario': horario_label,
                'HoraVirada': hora_virada,
                'Ano': r.get('Ano'),
                'Mes': r.get('Mes'),
                'Dia': r.get('Dia'),
                'Hora': r.get('Hora'),
                'Minuto': r.get('Minuto'),
            })

        res = ems.agrupar_espelho_manual(registros_filtrados, d1.date(), d2.date())
        log_action(f'Consultou Espelho Manual de {start_date} a {end_date}')
        return jsonify({
            'data': res['rows'],
            'num_pares': res['num_pares'],
            'colunas_batidas': res['colunas_batidas'],
            'total': len(res['rows']),
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/espelho_manual/export-excel', methods=['POST'])
@login_required
@permission_required('espelho_manual')
def api_espelho_manual_export_excel():
    import espelho_manual_service as ems

    data = request.json or {}
    records = data.get('records')
    if not records:
        return jsonify({'error': 'Sem dados para exportar'}), 400

    num_pares = data.get('num_pares') or 1
    output = ems.gerar_excel_espelho_manual(records, num_pares)
    log_action('Exportou Espelho Manual para Excel')
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name='espelho_manual.xlsx'
    )

@app.route('/api/espelho_manual/export-pdf', methods=['POST'])
@login_required
@permission_required('espelho_manual')
def api_espelho_manual_export_pdf():
    import espelho_manual_service as ems

    data = request.json or {}
    records = data.get('records')
    if not records:
        return jsonify({'error': 'Sem dados para exportar'}), 400

    num_pares = data.get('num_pares') or 1
    periodo = data.get('periodo') or ''
    emissao = get_local_now().strftime('%d/%m/%Y %H:%M')
    buffer = ems.gerar_pdf_espelho_manual(records, num_pares, periodo_str=periodo, emissao_str=emissao)
    log_action('Exportou Espelho Manual para PDF')
    return send_file(
        buffer,
        mimetype='application/pdf',
        as_attachment=True,
        download_name='espelho_manual.pdf'
    )

@app.route('/extrato_consignado')
@permission_required('extrato_consignado')
def extrato_consignado():
    log_action('Acessou menu de Extrato Consignado')
    permissions = get_menu_permissions()
    return render_template(
        'extrato_consignado.html',
        is_admin=session.get('is_admin'),
        permissions=permissions
    )

@app.route('/api/extrato_consignado/analisar', methods=['POST'])
@permission_required('extrato_consignado')
def api_extrato_consignado_analisar():
    import uuid, tempfile
    
    try:
        import extrato_consignado_service as ecs
    except ImportError as ie:
        return jsonify({
            'sucesso': False, 
            'mensagem': f'Módulo necessário não encontrado no servidor ({str(ie)}). Verifique se o pacote pdfplumber foi instalado ("pip install pdfplumber") e se o arquivo extrato_consignado_service.py foi enviado.'
        }), 500
    
    if 'pdf_file' not in request.files:
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum arquivo enviado.'}), 400
        
    file = request.files['pdf_file']
    if file.filename == '':
        return jsonify({'sucesso': False, 'mensagem': 'Nenhum arquivo selecionado.'}), 400
        
    if not file.filename.lower().endswith('.pdf'):
        return jsonify({'sucesso': False, 'mensagem': 'Formato inválido. O arquivo selecionado deve ser um PDF (.pdf).'}), 400
        
    try:
        file_bytes = file.read()
        if not file_bytes:
            return jsonify({'sucesso': False, 'mensagem': 'O arquivo PDF está vazio.'}), 400
            
        stream = io.BytesIO(file_bytes)
        is_valid, msg, metadados = ecs.validar_padrao_pdf(stream)
        if not is_valid:
            return jsonify({'sucesso': False, 'mensagem': msg}), 400
            
        stream.seek(0)
        df_detalhado, meta_extra = ecs.extrair_extrato_pdf(stream)
        if df_detalhado.empty:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum lançamento foi identificado no PDF.'}), 400
            
        df_consolidado = ecs.consolidar_por_colaborador(df_detalhado)
        
        total_linhas = len(df_detalhado)
        total_colaboradores = len(df_consolidado)
        valor_total = round(float(df_detalhado['Valor Consignado na Guia'].sum()), 2)
        competencia = str(df_detalhado['Comp. Apuração'].iloc[0]) if not df_detalhado.empty else ''
        vencimento = str(df_detalhado['Vencimento'].iloc[0]) if not df_detalhado.empty else ''
        
        resumo = {
            'total_linhas': total_linhas,
            'total_colaboradores': total_colaboradores,
            'valor_total': valor_total,
            'competencia': competencia,
            'vencimento': vencimento
        }
        
        # Prévia das primeiras 10 linhas
        previa = df_detalhado.head(10).to_dict(orient='records')
        
        # Salva dados em cache temporário por token UUID
        token = uuid.uuid4().hex
        temp_dir = tempfile.gettempdir()
        cache_data = {
            'detalhado': df_detalhado.to_dict(orient='records'),
            'consolidado': df_consolidado.to_dict(orient='records')
        }
        cache_path = os.path.join(temp_dir, f"consignado_cache_{token}.json")
        with open(cache_path, 'w', encoding='utf-8') as f_cache:
            json.dump(cache_data, f_cache)
            
        log_action(f'Analisou Extrato de Consignado: {file.filename} ({total_linhas} lançamentos, {total_colaboradores} colaboradores, R$ {valor_total:,.2f})')
        
        return jsonify({
            'sucesso': True,
            'token': token,
            'metadados': metadados,
            'resumo': resumo,
            'previa': previa
        })
        
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar PDF: {str(e)}'}), 500

@app.route('/extrato_consignado/download/<token>/<tipo>')
@permission_required('extrato_consignado')
def extrato_consignado_download(token, tipo):
    import extrato_consignado_service as ecs
    import tempfile, re
    
    # Validação do token contra path traversal
    if not token or not re.match(r'^[a-f0-9]{32}$', token):
        flash('Token de download inválido.', 'danger')
        return redirect(url_for('extrato_consignado'))
        
    temp_dir = tempfile.gettempdir()
    cache_path = os.path.join(temp_dir, f"consignado_cache_{token}.json")
    if not os.path.exists(cache_path):
        flash('Os dados processados expiraram ou não foram encontrados. Por favor, selecione e processe o arquivo novamente.', 'warning')
        return redirect(url_for('extrato_consignado'))
        
    try:
        with open(cache_path, 'r', encoding='utf-8') as f_cache:
            cache_data = json.load(f_cache)
            
        if tipo == 'detalhado':
            df = pd.DataFrame(cache_data.get('detalhado', []))
            output = ecs.gerar_excel_detalhado(df)
            filename = 'consignado.xlsx'
            log_action('Baixou Extrato Consignado Detalhado')
        elif tipo == 'consolidado':
            df = pd.DataFrame(cache_data.get('consolidado', []))
            output = ecs.gerar_excel_consolidado(df)
            filename = 'consignado_consolidado.xlsx'
            log_action('Baixou Extrato Consignado Consolidado por Colaborador')
        else:
            flash('Tipo de extrato inválido.', 'danger')
            return redirect(url_for('extrato_consignado'))
            
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        flash(f'Erro ao gerar planilha Excel: {str(e)}', 'danger')
        return redirect(url_for('extrato_consignado'))

@app.route('/processar_hora_extra', methods=['POST'])
@login_required
def processar_hora_extra():
    if 'arquivo_excel' not in request.files:
        flash('Nenhum arquivo enviado.', 'danger')
        return redirect(url_for('hora_extra_acumulada'))
        
    file = request.files['arquivo_excel']
    if file.filename == '':
        flash('Nenhum arquivo selecionado.', 'danger')
        return redirect(url_for('hora_extra_acumulada'))
        
    if not (file.filename.endswith('.xls') or file.filename.endswith('.xlsx')):
        flash('Formato de arquivo inválido. Use .xls ou .xlsx.', 'danger')
        return redirect(url_for('hora_extra_acumulada'))

    try:
        df = pd.read_excel(file)
        
        if 'CHAPA' not in df.columns or 'HORAEXTRAEXECUTADA' not in df.columns:
            flash('O arquivo deve conter as colunas CHAPA e HORAEXTRAEXECUTADA.', 'danger')
            return redirect(url_for('hora_extra_acumulada'))

        def hora_para_timedelta(hora_str):
            try:
                h, m, *s = map(int, str(hora_str).split(':'))
                seconds = s[0] if s else 0
                return datetime.timedelta(hours=h, minutes=m, seconds=seconds)
            except Exception:
                return datetime.timedelta(0)

        def timedelta_para_str(td):
            total_seconds = int(td.total_seconds())
            horas = total_seconds // 3600
            minutos = (total_seconds % 3600) // 60
            segundos = total_seconds % 60
            return f"{horas:02d}:{minutos:02d}:{segundos:02d}"

        df['HORAEXTRAEXECUTADA'] = df['HORAEXTRAEXECUTADA'].apply(hora_para_timedelta)
        resultado = df.groupby('CHAPA')['HORAEXTRAEXECUTADA'].sum().reset_index()
        resultado['HORAEXTRAEXECUTADA'] = resultado['HORAEXTRAEXECUTADA'].apply(timedelta_para_str)
        
        output = io.BytesIO()
        with pd.ExcelWriter(output, engine='openpyxl') as writer:
            resultado.to_excel(writer, index=False, sheet_name='Relatorio')
            
        output.seek(0)
        
        log_action('Processou planilha de Hora Extra Acumulada')
        
        return send_file(
            output,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            as_attachment=True,
            download_name='relatorio_hora_extra.xlsx'
        )

    except Exception as e:
        log_action(f'Erro ao processar Hora Extra Acumulada: {str(e)}')
        flash(f'Erro ao processar arquivo: {str(e)}', 'danger')
        return redirect(url_for('hora_extra_acumulada'))

@app.route('/intersticio')
@login_required
@permission_required('intersticio')
def intersticio():
    log_action('Acessou menu de Apuração de Interstício')
    permissions = get_menu_permissions()
    current_date = get_local_now().strftime('%Y-%m-%d')
    return render_template(
        'intersticio.html',
        is_admin=session.get('is_admin'),
        permissions=permissions,
        current_date=current_date
    )

@app.route('/api/intersticio', methods=['POST'])
@login_required
@permission_required('intersticio')
def api_intersticio():
    data = request.json
    selected_date = data.get('date') # Expected in 'YYYY-MM-DD'
    turno = data.get('turno') # 'A' or 'B'

    if not selected_date or not turno:
        return jsonify({'error': 'Data e Turno são obrigatórios'}), 400

    # Parse and format date to DD-MM-YYYY for Kairos API
    try:
        if '-' in selected_date:
            parts = selected_date.split('-')
            if len(parts[0]) == 4: # yyyy-mm-dd
                dt = datetime.datetime.strptime(selected_date, "%Y-%m-%d")
            else: # dd-mm-yyyy
                dt = datetime.datetime.strptime(selected_date, "%d-%m-%Y")
        elif '/' in selected_date:
            parts = selected_date.split('/')
            if len(parts[0]) == 4: # yyyy/mm/dd
                dt = datetime.datetime.strptime(selected_date, "%Y/%m/%d")
            else: # dd/mm/yyyy
                dt = datetime.datetime.strptime(selected_date, "%d/%m/%Y")
        else:
            raise ValueError()
    except ValueError:
        return jsonify({'error': 'Formato de data inválido'}), 400

    formatted_date = dt.strftime("%d-%m-%Y")
    day_of_week = dt.weekday() # 0 = Monday, 6 = Sunday

    # Determine database schedule filter code
    target_horario_codigo = '3001900001' if turno == 'A' else '3001900037'

    db = get_db_session()
    try:
        # Obter situação de demitido
        sit_demitido = db.query(Situacao).filter(Situacao.descricao.ilike('%Demitid%')).first()
        demitido_id = sit_demitido.id if sit_demitido else 1
        dt_end_of_day = datetime.datetime(dt.year, dt.month, dt.day, 23, 59, 59)

        # Get active employees of selected shift (ignoring employees dismissed on or before the selected date)
        employees_query = db.query(Pessoa).filter(
            Pessoa.horario_codigo == target_horario_codigo
        ).filter(
            or_(
                Pessoa.data_demissao.is_(None),
                Pessoa.data_demissao > dt_end_of_day
            )
        )
        if demitido_id:
            employees_query = employees_query.filter(
                ~and_(Pessoa.situacao_id == demitido_id, Pessoa.data_demissao.is_(None))
            )

        employees = employees_query.all()
        if not employees:
            return jsonify({'data': []}) # No employees in this shift

        # Create maps for quick lookup (por chapa, sem prefixo 300, CPF e PIS - identificadores unicos)
        employees_map = {}
        employees_by_cpf = {}
        employees_by_pis = {}
        for p in employees:
            if p.chapa:
                ch = str(p.chapa).strip()
                employees_map[ch] = p
                employees_map[ch.lstrip('0')] = p
                if ch.startswith('300') and len(ch) > 3:
                    employees_map[ch[3:]] = p
                    employees_map[ch[3:].lstrip('0')] = p
                try:
                    employees_map[str(int(ch))] = p
                except ValueError:
                    pass
            if p.cpf:
                cpf_clean = ''.join(filter(str.isdigit, str(p.cpf)))
                if cpf_clean:
                    employees_by_cpf[cpf_clean] = p
            if p.pis_pasep:
                pis_clean = ''.join(filter(str.isdigit, str(p.pis_pasep)))
                if pis_clean:
                    employees_by_pis[pis_clean] = p

        # Load full employee list from Kairos search people API for translation
        employees_info = fetch_all_employees_map()

        # Fetch appointments from Kairos API.
        # We'll fetch all records for the chosen day in batches/pages.
        all_records = []
        page = 1
        total_pages = 1
        
        while page <= total_pages:
            payload = {
                "DataInicio": formatted_date,
                "DataFim": formatted_date,
                "CalculoNaoAtualizado": "true",
                "Pagina": page,
                "ResponseType": "AS400V1",
                "IdsPessoa": [0] # Fetch for all
            }
            
            response = requests.post(
                app.config['KAIROS_API_URL'],
                json=payload,
                headers=app.config['KAIROS_HEADERS'],
                timeout=TIMEOUT
            )
            
            if response.status_code != 200:
                return jsonify({'error': 'Erro ao consultar API Kairos'}), 500
                
            resp_json = response.json()
            if not resp_json.get('Sucesso'):
                 return jsonify({'error': resp_json.get('Mensagem', 'Erro desconhecido na API')}), 500
            
            if 'Obj' in resp_json:
                all_records.extend(resp_json['Obj'])
            
            total_pages = resp_json.get('TotalPagina', 1)
            page += 1

        # We also need to map the sections and gerencias
        secoes_map = {s.codigo: s.descricao for s in db.query(Secao).all()}
        gerencias_map = {}
        links = db.query(GerenciaSecao).all()
        gerencias = {g.id: g.nome for g in db.query(Gerencia).all()}
        for link in links:
            gerencias_map[link.secao_codigo] = gerencias.get(link.gerencia_id, '')

        # Group punches by employee
        employee_punches = {}
        employee_obj_map = {}
        for r in all_records:
            mat = str(r.get('Matricula'))
            
            # Translate Kairos Matricula to DB Chapa/Cracha if possible
            emp_data = employees_info.get(mat, {})
            cracha = str(emp_data.get('Cracha', '')).strip() if emp_data.get('Cracha') is not None else ''
            cpf = ''.join(filter(str.isdigit, str(r.get('CPF', ''))))
            pis = ''.join(filter(str.isdigit, str(r.get('PIS', ''))))
            
            p = None
            for key_to_try in [cracha, cracha.lstrip('0'), mat, mat.lstrip('0')]:
                if key_to_try and key_to_try in employees_map:
                    p = employees_map[key_to_try]
                    break
            if not p and cpf and cpf in employees_by_cpf:
                p = employees_by_cpf[cpf]
            if not p and pis and pis in employees_by_pis:
                p = employees_by_pis[pis]
            
            if p:
                if p.chapa not in employee_punches:
                    employee_punches[p.chapa] = []
                    employee_obj_map[p.chapa] = p
                employee_punches[p.chapa].append(r)

        processed_data = []
        clock_groups = get_clock_groups(for_records=True)
        
        # Now, for each employee, check their latest punch
        for db_chapa, punches in employee_punches.items():
            # Sort punches chronologically to get the last one
            punches.sort(key=lambda x: (x.get('Hora', 0), x.get('Minuto', 0)))
            last_punch = punches[-1]
            p = employee_obj_map[db_chapa]
            
            p_hour = last_punch.get('Hora', 0)
            p_minute = last_punch.get('Minuto', 0)
            
            # Check if threshold is exceeded
            exceeded = False
            if turno == 'A':
                # Turno A threshold is 19:51
                if p_hour > 19 or (p_hour == 19 and p_minute >= 51):
                    exceeded = True
            else:
                # Turno B:
                # Monday to Thursday (weekday index 0 to 3): >= 05:51
                # Friday, Saturday, Sunday (weekday index 4 to 6): >= 04:51
                if day_of_week in [0, 1, 2, 3]: # Monday to Thursday
                    if p_hour > 5 or (p_hour == 5 and p_minute >= 51):
                        exceeded = True
                else: # Friday, Saturday, Sunday
                    if p_hour > 4 or (p_hour == 4 and p_minute >= 51):
                        exceeded = True
                        
            if exceeded:
                relogio_id = last_punch.get('RelogioID')
                local = get_location_by_clock_id(
                    relogio_id,
                    clock_groups=clock_groups,
                    numero_serie_rep=last_punch.get('NumeroSerieRep')
                )
                
                processed_data.append({
                    "Matricula": p.chapa,
                    "Nome": p.nome,
                    "DataFormatada": f"{last_punch.get('Dia'):02d}/{last_punch.get('Mes'):02d}/{last_punch.get('Ano')}",
                    "HoraFormatada": f"{p_hour:02d}:{p_minute:02d}",
                    "NomeFuncao": p.nome_funcao or "",
                    "Secao": secoes_map.get(p.secao_codigo, "") if p.secao_codigo else "",
                    "Gerencia": gerencias_map.get(p.secao_codigo, "") if p.secao_codigo else "",
                    "Local": local
                })

        # Sort by HoraFormatada (Departure Time) ascending, then Name
        processed_data.sort(key=lambda x: (x['HoraFormatada'], x['Nome']))
        
        log_action(f'Apurou interstício do Turno {turno} para data {formatted_date}')
        return jsonify({'data': processed_data})

    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500
    finally:
        db.close()

@app.route('/api/intersticio/bloquear', methods=['POST'])
@login_required
@permission_required('intersticio')
def api_intersticio_bloquear():
    try:
        data = request.json
        matriculas_list = data.get('matriculas', [])
        
        funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]
        
        if not funcionarios:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum funcionário selecionado.'})
            
        # 1. Buscar todos os relógios do sistema
        relogios = fetch_clocks()
        if not relogios:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum relógio encontrado para envio.'})
            
        relogio_list = []
        for r in relogios:
            num = r.get('RelogioNumero')
            if num is not None:
                try:
                    relogio_list.append(int(num))
                except ValueError:
                    pass

        relogio_list = filter_active_clock_ids(relogio_list)
        if not relogio_list:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum relógio ativo válido cadastrado.'})
            
        # 2. Configurações para comando de bloqueio (Excluir Lista de Credenciais e Excluir Lista de Pessoas)
        config_options = {
            "ExcluirListaCredenciais": True,
            "ExcluirListaPessoas": True
        }
        
        db = get_db_session()
        novo_agendamento = AgendamentoComando(
            usuario=session.get('username', 'Admin'),
            data_hora_execucao=get_local_now().replace(tzinfo=None),
            comandos=json.dumps(config_options),
            matriculas=json.dumps(funcionarios),
            relogios=json.dumps(relogio_list),
            observacao="Bloqueio interstício",
            status='Pendente'
        )
        db.add(novo_agendamento)
        db.commit()
        log_action(f"Criou agendamento imediato #{novo_agendamento.id} de bloqueio para {len(funcionarios)} funcionarios a partir do intersticio")
        db.close()

        return jsonify({
            'sucesso': True,
            'mensagem': 'Comandos de bloqueio encaminhados com sucesso para a fila de execução imediata.',
            'agendamento_id': novo_agendamento.id
        })
    except Exception as e:
        print(f"Erro no processamento do bloqueio: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/intersticio/desbloquear', methods=['POST'])
@login_required
@permission_required('intersticio')
def api_intersticio_desbloquear():
    try:
        data = request.json
        registros = data.get('registros', [])
        
        if not registros:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum funcionário selecionado.'})
            
        db = get_db_session()
        
        agrupamentos = {}
        erros = []
        processados_count = 0
        
        hoje = get_local_now()
        um_mes_atras = hoje - datetime.timedelta(days=30)
        
        start_date_str = um_mes_atras.strftime("%d-%m-%Y")
        end_date_str = hoje.strftime("%d-%m-%Y")
        
        for reg in registros:
            matricula = reg.get('matricula')
            data_saida_str = reg.get('data_saida')
            hora_saida_str = reg.get('hora_saida')
            
            if not matricula or not data_saida_str or not hora_saida_str:
                continue
                
            try:
                ponto_dt = datetime.datetime.strptime(f"{data_saida_str} {hora_saida_str}", "%d/%m/%Y %H:%M")
                liberacao_dt = ponto_dt + datetime.timedelta(hours=11)
                
                minute = liberacao_dt.minute
                rem = minute % 5
                if rem > 0:
                    liberacao_dt += datetime.timedelta(minutes=(5 - rem))
                liberacao_dt = liberacao_dt.replace(second=0, microsecond=0)
            except ValueError as val_err:
                erros.append(f"Formato de data/hora inválido para matrícula {matricula}: {val_err}")
                continue
                
            clock_ids = set()
            try:
                crachas_to_query = [int(matricula)]
                mat_str = str(matricula).strip()
                if mat_str.startswith('300') and len(mat_str) >= 10:
                    try:
                        crachas_to_query.append(int(mat_str[3:]))
                    except ValueError:
                        pass
                
                fc_res = fetch_cracha(matricula)
                if fc_res.get('sucesso') and fc_res.get('cracha'):
                    try:
                        crachas_to_query.append(int(fc_res.get('cracha')))
                    except ValueError:
                        pass

                crachas_to_query = list(dict.fromkeys(crachas_to_query))

                payload = {
                    "CrachasPessoa": crachas_to_query,
                    "DataInicio": start_date_str,
                    "DataFim": end_date_str,
                    "CalculoNaoAtualizado": "true",
                    "ResponseType": "AS400V1"
                }
                response = requests.post(
                    app.config['KAIROS_API_URL'],
                    json=payload,
                    headers=app.config['KAIROS_HEADERS'],
                    timeout=TIMEOUT
                )
                
                if response.status_code == 200:
                    resp_json = response.json()
                    sucesso = resp_json.get("Sucesso")
                    obj_list = resp_json.get("Obj")
                    if sucesso and isinstance(obj_list, list):
                        for item in obj_list:
                            relogio_id = item.get("RelogioID")
                            if relogio_id is not None:
                                clock_ids.add(int(relogio_id))
            except Exception as api_err:
                print(f"Erro ao buscar relógios do último mês para matrícula {matricula}: {api_err}")
                
            if not clock_ids:
                relogios_sistema = fetch_clocks()
                if relogios_sistema:
                    for r in relogios_sistema:
                        num = r.get('RelogioNumero')
                        if num is not None:
                            try:
                                clock_ids.add(int(num))
                            except ValueError:
                                pass

            clock_ids = set(filter_active_clock_ids(clock_ids))
            if not clock_ids:
                erros.append(f"Matrícula {matricula} não possui relógios ativos válidos para agendamento.")
                continue
                
            # Identificar a quais grupos ativos de relógios (locais de ponto) a matrícula pertence
            grupos_associados = []
            clock_groups = get_clock_groups(for_records=True, include_inactive=False)
            for grupo_nome, grupo_ids in clock_groups.items():
                if any(rid in grupo_ids for rid in clock_ids):
                    grupos_associados.append(grupo_nome)
            
            if not grupos_associados:
                # Caso a matrícula não pertença a nenhum grupo ativo, agrupa pelos relógios ativos específicos dela
                real_clock_ids = filter_active_clock_ids(
                    sorted(list({33 if cid == 35 else 34 if cid == 36 else cid for cid in clock_ids}))
                )
                if not real_clock_ids:
                    continue
                key = (liberacao_dt.strftime('%Y-%m-%d %H:%M:%S'), None, tuple(real_clock_ids))
                if key not in agrupamentos:
                    agrupamentos[key] = []
                if int(matricula) not in agrupamentos[key]:
                    agrupamentos[key].append(int(matricula))
            else:
                for grupo_nome in grupos_associados:
                    # Agrupa pelo local de ponto, contendo os números reais de relógio do grupo (33, 34)
                    grupo_clock_ids = filter_active_clock_ids(
                        sorted(list({33 if cid == 35 else 34 if cid == 36 else cid for cid in clock_groups[grupo_nome]}))
                    )
                    if not grupo_clock_ids:
                        continue
                    key = (liberacao_dt.strftime('%Y-%m-%d %H:%M:%S'), grupo_nome, tuple(grupo_clock_ids))
                    if key not in agrupamentos:
                        agrupamentos[key] = []
                    if int(matricula) not in agrupamentos[key]:
                        agrupamentos[key].append(int(matricula))
            
            processados_count += 1
            
        agendamentos_criados = []
        config_options = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }
        
        for (exec_dt_str, grupo_nome, clock_ids_tuple), matriculas_lote in agrupamentos.items():
            exec_dt = datetime.datetime.strptime(exec_dt_str, '%Y-%m-%d %H:%M:%S')
            
            novo_agendamento = AgendamentoComando(
                usuario=session.get('username', 'Admin'),
                data_hora_execucao=exec_dt,
                comandos=json.dumps(config_options),
                matriculas=json.dumps(matriculas_lote),
                relogios=json.dumps(list(clock_ids_tuple)),
                observacao="Desbloqueio do intersticio",
                status='Pendente'
            )
            db.add(novo_agendamento)
            db.commit()
            agendamentos_criados.append(novo_agendamento.id)
            local_info = f"local {grupo_nome}" if grupo_nome else f"relógios {list(clock_ids_tuple)}"
            log_action(f"Agendou desbloqueio do interstício #{novo_agendamento.id} para {len(matriculas_lote)} funcionários no {local_info} às {exec_dt_str}")
            
        db.close()
        
        msg = f"Agendamento de desbloqueio concluído para {processados_count} funcionários."
        if erros:
            msg += f" {len(erros)} avisos pendentes."
            
        return jsonify({
            'sucesso': True,
            'mensagem': msg,
            'agendamento_ids': agendamentos_criados,
            'erros': erros
        })
        
    except Exception as e:
        print(f"Erro no agendamento de desbloqueio: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500



@app.route('/admin/delete_user/<int:user_id>', methods=['POST'])
@permission_required('admin_users')
def delete_user(user_id):
    db = get_db_session()
    user = db.query(User).get(user_id)
    
    if not user:
        flash('Login não encontrado.', 'danger')
        db.close()
        return redirect(url_for('admin_users'))
        
    if user.username == 'admin':
        flash('Não é possível excluir o login admin principal.', 'danger')
        db.close()
        return redirect(url_for('admin_users'))
        
    username = user.username
    db.delete(user)
    db.commit()
    db.close()
    
    log_action(f'Excluiu login: {username}')
    flash(f'Login {username} excluído com sucesso.', 'success')
    return redirect(url_for('admin_users'))

# --- Helper Functions ---

def fetch_all_employees_map():
    """
    Fetches all employees from Kairos API and returns a dictionary {Matricula: {'Nome': ..., 'Cracha': ...}}.
    Iterates through all pages.
    """
    employees_map = {}
    page = 1
    total_pages = 1
    
    try:
        while page <= total_pages:
            payload = {
                "Pagina": page
            }
            
            response = requests.post(
                app.config['KAIROS_SEARCH_PEOPLE_URL'],
                json=payload,
                headers=app.config['KAIROS_HEADERS'],
                timeout=TIMEOUT
            )
            
            if response.status_code == 200:
                data = response.json()
                if data.get('Sucesso'):
                    total_pages = data.get('TotalPagina', 1)
                    if 'Obj' in data:
                        for person in data['Obj']:
                            mat = person.get('Matricula')
                            nome = person.get('Nome')
                            cracha = person.get('Cracha')
                            if mat:
                                employees_map[str(mat)] = {'Nome': nome, 'Cracha': cracha}
            
            page += 1
            
    except Exception as e:
        print(f"Error fetching all employees: {e}")
        
    return employees_map

def get_location_by_clock_id(clock_id, clock_groups=None, numero_serie_rep=None):
    equivalent_ids = set()
    if clock_id is not None:
        try:
            cid = int(clock_id)
            equivalent_ids.add(cid)
            # Particularidade Kairos:
            # RelogioID 35 (marcações) <-> RelogioNumero 33 (RELÓGIO 0171 - PI SAO FELIX)
            # RelogioID 36 (marcações) <-> RelogioNumero 34 (RELÓGIO 0172 - PI SAO FELIX)
            if cid in (33, 35):
                equivalent_ids.update([33, 35])
            elif cid in (34, 36):
                equivalent_ids.update([34, 36])
        except (ValueError, TypeError):
            pass

    if numero_serie_rep:
        nsr = str(numero_serie_rep).strip()
        if nsr.endswith('47008390000171'):
            equivalent_ids.update([33, 35])
        elif nsr.endswith('47008390000172'):
            equivalent_ids.update([34, 36])

    if not equivalent_ids:
        return ""

    if clock_groups is None:
        clock_groups = get_clock_groups(for_records=True)

    for location, ids in clock_groups.items():
        if any(eq_id in ids for eq_id in equivalent_ids):
            return location

    if equivalent_ids.intersection({33, 34, 35, 36}):
        return "PI SAO FELIX"

    return ""

# --- Kairos API & Reports ---

@app.route('/api/appointments', methods=['POST'])
@login_required
def get_appointments():
    data = request.json
    start_date = data.get('start_date')
    end_date = data.get('end_date')
    selected_locations = data.get('locais') # Lista de locais selecionados
    selected_horarios = data.get('horarios') # Lista de códigos de horários selecionados
    selected_location = data.get('local') # Fallback para compatibilidade

    if not start_date or not end_date:
        return jsonify({'error': 'Datas de início e fim são obrigatórias'}), 400
        
    # Validation
    try:
        # Prevent unconverted data remains by trimming the year part if it's too long
        sd_parts = start_date.split('-')
        if len(sd_parts) == 3 and len(sd_parts[2]) > 4:
             sd_parts[2] = sd_parts[2][:4]
             start_date = "-".join(sd_parts)

        ed_parts = end_date.split('-')
        if len(ed_parts) == 3 and len(ed_parts[2]) > 4:
             ed_parts[2] = ed_parts[2][:4]
             end_date = "-".join(ed_parts)

        d1 = datetime.datetime.strptime(start_date, "%d-%m-%Y")
        d2 = datetime.datetime.strptime(end_date, "%d-%m-%Y")
        days_diff = abs((d2 - d1).days)
    except ValueError as e:
        return jsonify({'error': f'Formato de data inválido. Use o calendário.'}), 400

    req_matricula = data.get('matricula')
    if req_matricula and req_matricula.strip():
        if days_diff > 365:
             return jsonify({'error': 'Para consulta individual, o intervalo máximo é de 365 dias'}), 400
    else:
        if days_diff > 5:
             return jsonify({'error': 'Para consulta geral, o intervalo máximo é de 5 dias'}), 400

    all_records = []
    page = 1
    total_pages = 1
    
    try:
        while page <= total_pages:
            payload = {
                "DataInicio": start_date,
                "DataFim": end_date,
                "CalculoNaoAtualizado": "true",
                "Pagina": page,
                "ResponseType": "AS400V1"
            }
            
            matricula = data.get('matricula')
            if matricula and matricula.strip():
                try:
                    payload["CrachasPessoa"] = [int(matricula)]
                except ValueError:
                    return jsonify({'error': 'Matrícula deve ser um número'}), 400
            else:
                payload["IdsPessoa"] = [0]
            
            response = requests.post(
                app.config['KAIROS_API_URL'],
                json=payload,
                headers=app.config['KAIROS_HEADERS'],
                timeout=TIMEOUT
            )
            
            if response.status_code != 200:
                return jsonify({'error': 'Erro ao consultar API Kairos'}), 500
                
            resp_json = response.json()
            
            if not resp_json.get('Sucesso'):
                 return jsonify({'error': resp_json.get('Mensagem', 'Erro desconhecido na API')}), 500
            
            if 'Obj' in resp_json:
                all_records.extend(resp_json['Obj'])
            
            total_pages = resp_json.get('TotalPagina', 1)
            page += 1
            
        # --- Fetch Employee Names & Cracha ---
        employees_info = {}
        
        # If searching by specific matricula, fetch just that one
        if matricula and matricula.strip():
             try:
                people_payload = {"Cracha": int(matricula)}
                p_response = requests.post(
                    app.config['KAIROS_SEARCH_PEOPLE_URL'],
                    json=people_payload,
                    headers=app.config['KAIROS_HEADERS'],
                    timeout=TIMEOUT
                )
                if p_response.status_code == 200:
                    p_data = p_response.json()
                    if p_data.get('Sucesso') and p_data.get('Obj'):
                        person_obj = p_data['Obj'][0]
                        found_name = person_obj.get('Nome', '')
                        found_cracha = person_obj.get('Cracha', '')
                        
                        # Apply this name to all records found, handling potential matricula format mismatches
                        for r in all_records:
                            r_mat = str(r.get('Matricula'))
                            employees_info[r_mat] = {'Nome': found_name, 'Cracha': found_cracha}
             except Exception as e:
                print(f"Error fetching name for matricula {matricula}: {e}")
        else:
            # Bulk fetch all employees
            employees_info = fetch_all_employees_map()
                
        start_time_str = data.get('start_time')
        end_time_str = data.get('end_time')

        start_time_obj = None
        end_time_obj = None

        if start_time_str and start_time_str.strip():
            try:
                st_h, st_m = map(int, start_time_str.strip().split(':'))
                start_time_obj = datetime.time(st_h, st_m)
            except ValueError:
                pass

        if end_time_str and end_time_str.strip():
            try:
                et_h, et_m = map(int, end_time_str.strip().split(':'))
                end_time_obj = datetime.time(et_h, et_m)
            except ValueError:
                pass

        # Carregar horários e pessoas do banco local para vinculação e filtro
        db = get_db_session()
        try:
            horarios_db = {h.codigo: h.descricao for h in db.query(Horario).all()}
            pessoas_db = db.query(Pessoa.chapa, Pessoa.nome, Pessoa.horario_codigo).all()
        finally:
            db.close()

        pessoas_by_chapa = {}
        pessoas_by_nome = {}
        for p in pessoas_db:
            if p.chapa:
                chapa_str = str(p.chapa).strip()
                pessoas_by_chapa[chapa_str] = p.horario_codigo
                pessoas_by_chapa[chapa_str.lstrip('0')] = p.horario_codigo
                try:
                    pessoas_by_chapa[str(int(chapa_str))] = p.horario_codigo
                except ValueError:
                    pass
            if p.nome:
                pessoas_by_nome[p.nome.strip().upper()] = p.horario_codigo

        # Process records for display
        processed_data = []
        clock_groups = get_clock_groups(for_records=True)
        for r in all_records:
            mat = r.get('Matricula')
            str_mat = str(mat)
            
            emp_data = employees_info.get(str_mat, {})
            nome = emp_data.get('Nome', '')
            display_matricula = emp_data.get('Cracha', mat)
            
            relogio_id = r.get('RelogioID')
            local = get_location_by_clock_id(
                relogio_id,
                clock_groups=clock_groups,
                numero_serie_rep=r.get('NumeroSerieRep')
            )

            # Apply location filter (múltiplos locais ou individual)
            if selected_locations is not None:
                if 'Todos' not in selected_locations and local not in selected_locations:
                    continue
            elif selected_location and selected_location.strip() and selected_location != 'Todos':
                if local != selected_location:
                    continue

            # Buscar vínculo de horário da pessoa no cadastro local
            horario_cod = None
            str_display = str(display_matricula).strip() if display_matricula is not None else ''
            for key_to_try in [str_display, str_display.lstrip('0'), str_mat.strip(), str_mat.strip().lstrip('0')]:
                if key_to_try and key_to_try in pessoas_by_chapa:
                    horario_cod = pessoas_by_chapa[key_to_try]
                    break
            if not horario_cod and nome:
                horario_cod = pessoas_by_nome.get(nome.strip().upper())

            # Apply horario filter (múltiplos horários)
            if selected_horarios is not None:
                if 'Todos' not in selected_horarios:
                    target_cod = horario_cod if horario_cod else '__SEM_HORARIO__'
                    if target_cod not in selected_horarios and (horario_cod is None or horario_cod not in selected_horarios):
                        continue

            horario_desc = horarios_db.get(horario_cod, '') if horario_cod else ''
            horario_label = horario_desc if horario_desc else (horario_cod if horario_cod else 'Não associado')

            # Apply time filter
            rec_hora = r.get('Hora')
            rec_minuto = r.get('Minuto')
            if rec_hora is not None and rec_minuto is not None:
                rec_time = datetime.time(rec_hora, rec_minuto)
                if start_time_obj and rec_time < start_time_obj:
                    continue
                if end_time_obj and rec_time > end_time_obj:
                    continue

            processed_data.append({
                "Matricula": display_matricula,
                "Nome": nome,
                "Local": local,
                "Horario": horario_label,
                "HorarioCodigo": horario_cod or '',
                "RelogioID": relogio_id,
                "NumeroSerieRep": r.get('NumeroSerieRep'),
                "Dia": r.get('Dia'),
                "Mes": r.get('Mes'),
                "Ano": r.get('Ano'),
                "Hora": r.get('Hora'),
                "Minuto": r.get('Minuto'),
                "DataFormatada": f"{r.get('Dia'):02d}/{r.get('Mes'):02d}/{r.get('Ano')}",
                "HoraFormatada": f"{r.get('Hora'):02d}:{r.get('Minuto'):02d}"
            })
            
        # Sort by Date and Time
        processed_data.sort(key=lambda x: (x['Ano'], x['Mes'], x['Dia'], x['Hora'], x['Minuto']))
            
        log_action(f'Consultou apontamentos de {start_date} a {end_date}')
        return jsonify({'data': processed_data})

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/exportar_csv_file', methods=['POST'])
@permission_required('exportar_csv')
def exportar_csv_file():
    import csv
    import io
    
    data = request.json
    start_date = data.get('start_date')
    end_date = data.get('end_date')
    selected_location = data.get('local') # Get location filter

    if not start_date or not end_date:
        return jsonify({'error': 'Datas de início e fim são obrigatórias'}), 400
        
    # Validation
    try:
        # Prevent unconverted data remains by trimming the year part if it's too long
        sd_parts = start_date.split('-')
        if len(sd_parts) == 3 and len(sd_parts[2]) > 4:
             sd_parts[2] = sd_parts[2][:4]
             start_date = "-".join(sd_parts)

        ed_parts = end_date.split('-')
        if len(ed_parts) == 3 and len(ed_parts[2]) > 4:
             ed_parts[2] = ed_parts[2][:4]
             end_date = "-".join(ed_parts)

        d1 = datetime.datetime.strptime(start_date, "%d-%m-%Y")
        d2 = datetime.datetime.strptime(end_date, "%d-%m-%Y")
        days_diff = abs((d2 - d1).days)
    except ValueError as e:
        return jsonify({'error': f'Formato de data inválido. Use o calendário.'}), 400

    # 6 months (185 days) limit for any request
    if days_diff > 185:
         return jsonify({'error': 'O intervalo máximo para a exportação de CSV é de 6 meses (185 dias)'}), 400

    all_records = []
    
    session_http = requests.Session()
    from urllib3.util import Retry
    from requests.adapters import HTTPAdapter
    import time
    
    retries = Retry(
        total=5,
        backoff_factor=0.5,
        status_forcelist=[500, 502, 503, 504],
        raise_on_status=False
    )
    session_http.mount('http://', HTTPAdapter(max_retries=retries))
    session_http.mount('https://', HTTPAdapter(max_retries=retries))
    
    current_start = d1
    try:
        while current_start <= d2:
            current_end = min(current_start + datetime.timedelta(days=4), d2)
            chunk_start_str = current_start.strftime("%d-%m-%Y")
            chunk_end_str = current_end.strftime("%d-%m-%Y")
            
            page = 1
            total_pages = 1
            while page <= total_pages:
                payload = {
                    "DataInicio": chunk_start_str,
                    "DataFim": chunk_end_str,
                    "CalculoNaoAtualizado": "true",
                    "Pagina": page,
                    "ResponseType": "AS400V1"
                }
                
                matricula = data.get('matricula')
                if matricula and matricula.strip():
                    try:
                        payload["CrachasPessoa"] = [int(matricula)]
                    except ValueError:
                        return jsonify({'error': 'Matrícula deve ser um número'}), 400
                else:
                    payload["IdsPessoa"] = [0]
                
                response = session_http.post(
                    app.config['KAIROS_API_URL'],
                    json=payload,
                    headers=app.config['KAIROS_HEADERS'],
                    timeout=TIMEOUT
                )
                
                if response.status_code != 200:
                    return jsonify({'error': f'Erro ao consultar API Kairos para o período {chunk_start_str} a {chunk_end_str}'}), 500
                    
                resp_json = response.json()
                
                if not resp_json.get('Sucesso'):
                     return jsonify({'error': resp_json.get('Mensagem', 'Erro desconhecido na API')}), 500
                
                if 'Obj' in resp_json:
                    all_records.extend(resp_json['Obj'])
                
                total_pages = resp_json.get('TotalPagina', 1)
                page += 1
            
            current_start = current_end + datetime.timedelta(days=1)
            # Tiny sleep to avoid hammering the external API
            time.sleep(0.2)
            
        # --- Fetch Employee Names & Cracha ---
        employees_info = {}
        
        # If searching by specific matricula, fetch just that one
        if matricula and matricula.strip():
             try:
                people_payload = {"Cracha": int(matricula)}
                p_response = session_http.post(
                    app.config['KAIROS_SEARCH_PEOPLE_URL'],
                    json=people_payload,
                    headers=app.config['KAIROS_HEADERS'],
                    timeout=TIMEOUT
                )
                if p_response.status_code == 200:
                    p_data = p_response.json()
                    if p_data.get('Sucesso') and p_data.get('Obj'):
                        person_obj = p_data['Obj'][0]
                        found_name = person_obj.get('Nome', '')
                        found_cracha = person_obj.get('Cracha', '')
                        
                        # Apply this name to all records found
                        for r in all_records:
                            r_mat = str(r.get('Matricula'))
                            employees_info[r_mat] = {'Nome': found_name, 'Cracha': found_cracha}
             except Exception as e:
                print(f"Error fetching name for matricula {matricula}: {e}")
        else:
            # Bulk fetch all employees
            employees_info = fetch_all_employees_map()
                
        # Process records for export
        processed_data = []
        clock_groups = get_clock_groups(for_records=True)
        for r in all_records:
            mat = r.get('Matricula')
            str_mat = str(mat)
            
            emp_data = employees_info.get(str_mat, {})
            nome = emp_data.get('Nome', '')
            display_matricula = emp_data.get('Cracha', mat)
            
            relogio_id = r.get('RelogioID')
            local = get_location_by_clock_id(
                relogio_id,
                clock_groups=clock_groups,
                numero_serie_rep=r.get('NumeroSerieRep')
            )

            # Apply location filter
            if selected_location and selected_location.strip() and selected_location != 'Todos':
                if local != selected_location:
                    continue

            processed_data.append({
                "Matricula": display_matricula,
                "Nome": nome,
                "Local": local,
                "RelogioID": relogio_id,
                "NumeroSerieRep": r.get('NumeroSerieRep'),
                "Dia": r.get('Dia'),
                "Mes": r.get('Mes'),
                "Ano": r.get('Ano'),
                "Hora": r.get('Hora'),
                "Minuto": r.get('Minuto'),
                "DataFormatada": f"{r.get('Dia'):02d}/{r.get('Mes'):02d}/{r.get('Ano')}",
                "HoraFormatada": f"{r.get('Hora'):02d}:{r.get('Minuto'):02d}"
            })
            
        # Sort by Date and Time
        processed_data.sort(key=lambda x: (x['Ano'], x['Mes'], x['Dia'], x['Hora'], x['Minuto']))
            
        log_action(f'Exportou apontamentos em CSV de {start_date} a {end_date}')
        
        # Generate CSV in memory
        output = io.StringIO()
        # Add BOM for excel compatibility in Windows/Brazil
        output.write('\ufeff')
        writer = csv.writer(output, delimiter=';')
        
        # Columns matching the ones generated in excel from Marcações
        writer.writerow(["Matricula", "Nome", "Local", "RelogioID", "NumeroSerieRep", "DataFormatada", "HoraFormatada"])
        
        for r in processed_data:
            writer.writerow([
                r.get("Matricula", ""),
                r.get("Nome", ""),
                r.get("Local", ""),
                r.get("RelogioID", ""),
                r.get("NumeroSerieRep", ""),
                r.get("DataFormatada", ""),
                r.get("HoraFormatada", "")
            ])
            
        csv_content = output.getvalue()
        return send_file(
            io.BytesIO(csv_content.encode('utf-8')),
            mimetype='text/csv',
            as_attachment=True,
            download_name=f'relatorio_ponto_{start_date}_a_{end_date}.csv'
        )

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/admin/locais_ponto', methods=['POST'])
@permission_required('admin_locais_ponto')
def api_admin_locais_ponto():
    data = request.json
    start_date = data.get('start_date')
    end_date = data.get('end_date')
    matriculas = data.get('matriculas', [])

    if not start_date or not end_date or not matriculas:
        return jsonify({'error': 'Datas e lista de matrículas são obrigatórias'}), 400
        
    try:
        sd_parts = start_date.split('-')
        if len(sd_parts) == 3 and len(sd_parts[2]) > 4:
             sd_parts[2] = sd_parts[2][:4]
             start_date = "-".join(sd_parts)

        ed_parts = end_date.split('-')
        if len(ed_parts) == 3 and len(ed_parts[2]) > 4:
             ed_parts[2] = ed_parts[2][:4]
             end_date = "-".join(ed_parts)

        datetime.datetime.strptime(start_date, "%d-%m-%Y")
        datetime.datetime.strptime(end_date, "%d-%m-%Y")
    except ValueError:
        return jsonify({'error': 'Formato de data inválido'}), 400

    clock_groups = get_clock_groups(for_records=True)
    grupo_crachas = {grupo: set() for grupo in clock_groups}
    crachas_sem_dados = []
    crachas_inexistentes = []

    try:
        for cracha in matriculas:
            payload = {
                "CrachasPessoa": [cracha],
                "DataInicio": start_date,
                "DataFim": end_date,
                "CalculoNaoAtualizado": "true",
                "ResponseType": "AS400V1"
            }
            
            response = requests.post(
                app.config['KAIROS_API_URL'],
                json=payload,
                headers=app.config['KAIROS_HEADERS'],
                timeout=TIMEOUT
            )
            
            if response.status_code == 200:
                resp_json = response.json()
                sucesso = resp_json.get("Sucesso")
                obj_list = resp_json.get("Obj")
                
                if sucesso and isinstance(obj_list, list) and len(obj_list) > 0:
                    relogio_ids = set()
                    for item in obj_list:
                        relogio_id = item.get("RelogioID")
                        if relogio_id is not None:
                            relogio_ids.add(relogio_id)
                            
                    for grupo, ids_grupo in clock_groups.items():
                        if any(relogio_id in ids_grupo for relogio_id in relogio_ids):
                            grupo_crachas[grupo].add(cracha)
                            
                elif sucesso and isinstance(obj_list, list) and len(obj_list) == 0:
                    crachas_sem_dados.append(cracha)
                elif not sucesso and obj_list is None:
                    crachas_inexistentes.append(cracha)
            else:
                print(f"Erro ao consultar api/admin/locais_ponto crachá {cracha}: {response.status_code}")
                # We log it but continue processing the rest
                
        # Convert sets to sorted lists for JSON serialization
        grupo_crachas_serializable = {
            k: sorted(list(v)) for k, v in grupo_crachas.items() if v
        }
        
        log_action(f'Consultou Locais de Ponto para {len(matriculas)} matrículas ({start_date} a {end_date})')
        
        return jsonify({
            'data': {
                'grupo_crachas': grupo_crachas_serializable,
                'crachas_sem_dados': sorted(crachas_sem_dados),
                'crachas_inexistentes': sorted(crachas_inexistentes)
            }
        })
        
    except Exception as e:
         print(f"Error in api_admin_locais_ponto: {e}")
         return jsonify({'error': str(e)}), 500

# --- Envio de Comandos API ---

@app.route('/api/envio_comando/relogios', methods=['GET'])
@permission_required('envio_comando')
def api_envio_comando_relogios():
    log_action('Consultou lista de relógios disponíveis')
    relogios = fetch_clocks()
    disabled_ids = get_disabled_clock_ids()
    if disabled_ids and relogios:
        relogios = [
            r for r in relogios
            if r.get('RelogioNumero') is None or int(r.get('RelogioNumero')) not in disabled_ids
        ]
    return jsonify(relogios)

@app.route('/api/envio_comando/processar', methods=['POST'])
@permission_required('envio_comando')
def api_envio_comando_processar():
    try:
        comandos_str = request.form.get('comandos', '{}')
        relogios_str = request.form.get('relogios', '[]')
        matriculas_str = request.form.get('matriculas', '')
        
        config_options = json.loads(comandos_str)
        relogio_list = filter_active_clock_ids(json.loads(relogios_str))
        if not relogio_list:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum relógio ativo selecionado (os relógios informados estão em grupos desativados).'}), 400
        relogios_str = json.dumps(relogio_list)
        
        pesquisa_falha = []
        crachas_sucesso = []
        falha_file_name = None
        funcionarios = []
        
        if matriculas_str:
            matriculas_list = json.loads(matriculas_str)
            funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]
        elif 'arquivo' in request.files:
            file = request.files['arquivo']
            if file.filename != '':
                content = file.read().decode('utf-8')
                linhas = content.split('\n')
                for linha in linhas:
                    linha = linha.strip()
                    if linha and linha.isdigit():
                        funcionarios.append(int(linha))
        
        if not funcionarios:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum funcionário fornecido.'})
            
        observacao = request.form.get('observacao', '').strip()

        db = get_db_session()
        novo_agendamento = AgendamentoComando(
            usuario=session.get('username', 'Admin'),
            data_hora_execucao=get_local_now().replace(tzinfo=None),
            comandos=comandos_str,
            matriculas=json.dumps(funcionarios),
            relogios=relogios_str,
            observacao=observacao if observacao else None,
            status='Pendente'
        )
        db.add(novo_agendamento)
        db.commit()
        log_action(f"Criou agendamento imediato #{novo_agendamento.id} de comandos para {len(funcionarios)} funcionarios")
        db.close()

        return jsonify({
            'sucesso': True,
            'mensagem': 'Comandos encaminhados com sucesso para a fila de execução imediata.',
            'agendamento_id': novo_agendamento.id
        })

    except Exception as e:
        print(f"Erro no processamento: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

# --- Agendamento de Comandos API e Worker ---

def execute_recurrent_command(command_id, executed_by_user="Sistema (Recorrente)"):
    """
    Executa a lógica de um comando recorrente (manualmente ou via worker agendado).
    """
    db = get_db_session()
    log_filepath = None
    log_filename = None
    try:
        command = db.query(ComandoRecorrente).get(command_id)
        if not command:
            print(f"[AGENDAMENTO WORKER] Comando recorrente #{command_id} não encontrado.")
            return False

        now = get_local_now()
        now_naive = now.replace(tzinfo=None)

        command.ultimo_disparo = now_naive
        db.commit()

        log_filename = f"documents/log_recorrente_{command.id}.txt"
        log_filepath = os.path.join(app.root_path, 'static', log_filename)
        os.makedirs(os.path.dirname(log_filepath), exist_ok=True)

        with open(log_filepath, 'w', encoding='utf-8') as f_log:
            f_log.write(f"--- LOG DE EXECUÇÃO RECORRENTE #{command.id} ---\n")
            f_log.write(f"Tipo: {command.tipo}\n")
            f_log.write(f"Executado por: {executed_by_user}\n")
            f_log.write(f"Data/Hora de Início: {now.strftime('%d/%m/%Y %H:%M:%S')}\n\n")
            f_log.flush()

            if command.tipo == 'datahora':
                for line in run_relogio_automation('datahora', relogio_ids=None):
                    f_log.write(fix_utf8_mojibake(line))
                    f_log.flush()
            elif command.tipo == 'ponteiro':
                yesterday = now - datetime.timedelta(days=1)
                yesterday_str = yesterday.strftime('%d/%m/%Y')
                for line in run_relogio_automation('ponteiro', data_personalizada=yesterday_str, relogio_ids=None):
                    f_log.write(fix_utf8_mojibake(line))
                    f_log.flush()
            elif command.tipo in ('verificacao_conclusao', 'verificacao_envio_funcionario', 'verificacao_excluir_funcionario'):
                for line in run_relogio_automation(command.tipo, relogio_ids=None):
                    f_log.write(fix_utf8_mojibake(line))
                    f_log.flush()
            elif command.tipo == 'desbloqueio_ferias':
                f_log.write("Iniciando rotina de Desbloqueio de Férias...\n")
                f_log.flush()
                
                # 1. Obter ontem (D-1)
                ontem = now.date() - datetime.timedelta(days=1)
                dt_fim_start = datetime.datetime(ontem.year, ontem.month, ontem.day, 0, 0, 0)
                dt_fim_end = datetime.datetime(ontem.year, ontem.month, ontem.day, 23, 59, 59)
                
                f_log.write(f"Filtrando pessoas com Fim das Férias em: {ontem.strftime('%d/%m/%Y')}\n")
                f_log.flush()
                
                # 2. Consultar pessoas
                pessoas = db.query(Pessoa).filter(
                    Pessoa.data_fim_ferias != None,
                    Pessoa.data_fim_ferias >= dt_fim_start,
                    Pessoa.data_fim_ferias <= dt_fim_end
                ).all()
                
                if not pessoas:
                    f_log.write("Nenhuma pessoa encontrada com fim das férias na data filtrada.\n")
                    f_log.flush()
                else:
                    matriculas = [p.chapa for p in pessoas if p.chapa]
                    f_log.write(f"Encontrados {len(pessoas)} colaboradores:\n")
                    for p in pessoas:
                        f_log.write(f" - Chapa: {p.chapa} | Nome: {p.nome}\n")
                    f_log.write("\n")
                    f_log.flush()
                    
                    # 3. Calcular período de apuração de 2 meses
                    def subtrair_meses_local(dt, meses):
                        import calendar
                        m = dt.month - meses
                        y = dt.year
                        while m <= 0:
                            m += 12
                            y -= 1
                        _, last_d = calendar.monthrange(y, m)
                        d = min(dt.day, last_d)
                        return datetime.date(y, m, d)
                    
                    start_date_obj = subtrair_meses_local(now.date(), 2)
                    end_date_obj = now.date()
                    
                    start_date_str = start_date_obj.strftime('%d-%m-%Y')
                    end_date_str = end_date_obj.strftime('%d-%m-%Y')
                    
                    f_log.write(f"Período de apuração dos locais de ponto: {start_date_obj.strftime('%d/%m/%Y')} a {end_date_obj.strftime('%d/%m/%Y')}\n")
                    f_log.write("Consultando API do Kairos...\n\n")
                    f_log.flush()
                    
                    clock_groups = get_clock_groups(for_records=True, include_inactive=False)
                    grupo_crachas = {grupo: set() for grupo in clock_groups}
                    crachas_sem_dados = []
                    crachas_inexistentes = []
                    
                    # 4. Consultar locais de ponto para cada colaborador
                    for p in pessoas:
                        cracha = p.chapa
                        f_log.write(f"Consultando chapa {cracha} ({p.nome})... ")
                        f_log.flush()
                        
                        payload = {
                            "CrachasPessoa": [cracha],
                            "DataInicio": start_date_str,
                            "DataFim": end_date_str,
                            "CalculoNaoAtualizado": "true",
                            "ResponseType": "AS400V1"
                        }
                        
                        try:
                            response = requests.post(
                                app.config['KAIROS_API_URL'],
                                json=payload,
                                headers=app.config['KAIROS_HEADERS'],
                                timeout=TIMEOUT
                            )
                            
                            if response.status_code == 200:
                                resp_json = response.json()
                                sucesso = resp_json.get("Sucesso")
                                obj_list = resp_json.get("Obj")
                                
                                if sucesso and isinstance(obj_list, list) and len(obj_list) > 0:
                                    relogio_ids = set()
                                    for item in obj_list:
                                        relogio_id = item.get("RelogioID")
                                        if relogio_id is not None:
                                            relogio_ids.add(relogio_id)
                                            
                                    grupos_encontrados = []
                                    for grupo, ids_grupo in clock_groups.items():
                                        if any(relogio_id in ids_grupo for relogio_id in relogio_ids):
                                            grupo_crachas[grupo].add(cracha)
                                            grupos_encontrados.append(grupo)
                                    
                                    f_log.write(f"OK. Relógios: {list(relogio_ids)}. Locais: {grupos_encontrados}\n")
                                    
                                elif sucesso and isinstance(obj_list, list) and len(obj_list) == 0:
                                    crachas_sem_dados.append(cracha)
                                    f_log.write("Sem marcação de ponto no período.\n")
                                elif not sucesso and obj_list is None:
                                    crachas_inexistentes.append(cracha)
                                    f_log.write("Chapa não encontrada na base do Kairos.\n")
                                else:
                                    f_log.write("Erro na resposta da API.\n")
                            else:
                                f_log.write(f"Erro HTTP {response.status_code}.\n")
                        except Exception as e_api:
                            f_log.write(f"Falha na requisição: {str(e_api)}.\n")
                        f_log.flush()
                    
                    # 5. Criar agendamentos para cada grupo
                    f_log.write("\nAgendando comandos de desbloqueio na fila imediata...\n")
                    f_log.flush()
                    
                    config_options = {
                        'EnviarListaCredenciais': True,
                        'EnviarListaTemplate': True
                    }
                    
                    agendamentos_criados = 0
                    for grupo, crachas in grupo_crachas.items():
                        if crachas:
                            clock_ids = filter_active_clock_ids(
                                sorted(list({33 if cid == 35 else 34 if cid == 36 else cid for cid in clock_groups.get(grupo, [])}))
                            )
                            if clock_ids:
                                novo_agendamento = AgendamentoComando(
                                    usuario=f"Sistema (Recorrente Desbloqueio #{command.id})",
                                    data_hora_execucao=get_local_now().replace(tzinfo=None),
                                    comandos=json.dumps(config_options),
                                    matriculas=json.dumps(list(crachas)),
                                    relogios=json.dumps(clock_ids),
                                    observacao="Desbloqueio de Férias",
                                    status='Pendente'
                                )
                                db.add(novo_agendamento)
                                db.flush() # Gerar ID do agendamento
                                
                                f_log.write(f" -> Criado agendamento #{novo_agendamento.id} para o local '{grupo}' com as chapas: {list(crachas)}\n")
                                f_log.flush()
                                agendamentos_criados += 1
                    
                    if agendamentos_criados > 0:
                        db.commit()
                        f_log.write(f"\nTotal de {agendamentos_criados} agendamentos gerados com sucesso na fila imediata.\n")
                    else:
                        f_log.write("\nNenhum agendamento gerado (nenhum local correspondente encontrado).\n")
                    f_log.flush()

            elif command.tipo == 'bloqueio_ferias':
                f_log.write("Iniciando rotina de Bloqueio de Férias...\n")
                f_log.flush()
                
                # 1. Obter data de início das férias desejada (hoje)
                hoje = now.date()
                dt_ini_start = datetime.datetime(hoje.year, hoje.month, hoje.day, 0, 0, 0)
                dt_ini_end = datetime.datetime(hoje.year, hoje.month, hoje.day, 23, 59, 59)
                
                f_log.write(f"Filtrando pessoas com Início das Férias em: {hoje.strftime('%d/%m/%Y')}\n")
                f_log.flush()
                
                # 2. Consultar pessoas
                pessoas = db.query(Pessoa).filter(
                    Pessoa.data_inicio_ferias != None,
                    Pessoa.data_inicio_ferias >= dt_ini_start,
                    Pessoa.data_inicio_ferias <= dt_ini_end
                ).all()
                
                if not pessoas:
                    f_log.write("Nenhuma pessoa encontrada com início das férias na data atual.\n")
                    f_log.flush()
                else:
                    funcionarios = [int(p.chapa) for p in pessoas if p.chapa and str(p.chapa).isdigit()]
                    f_log.write(f"Encontrados {len(pessoas)} colaboradores:\n")
                    for p in pessoas:
                        f_log.write(f" - Chapa: {p.chapa} | Nome: {p.nome}\n")
                    f_log.write("\n")
                    f_log.flush()
                    
                    if not funcionarios:
                        f_log.write("Nenhuma chapa numérica válida para bloqueio.\n")
                        f_log.flush()
                    else:
                        # 3. Buscar todos os relógios ativos
                        f_log.write("Buscando relógios cadastrados no sistema...\n")
                        f_log.flush()
                        
                        relogios = fetch_clocks()
                        relogio_list = []
                        if relogios:
                            for r in relogios:
                                num = r.get('RelogioNumero')
                                if num is not None:
                                    try:
                                        relogio_list.append(int(num))
                                    except ValueError:
                                        pass

                        relogio_list = filter_active_clock_ids(relogio_list)
                        if not relogio_list:
                            f_log.write("Nenhum relógio ativo válido encontrado para envio.\n")
                            f_log.flush()
                        else:
                            f_log.write(f"Relógios ativos encontrados ({len(relogio_list)}): {relogio_list}\n")
                            f_log.write("Agendando comandos de bloqueio (Excluir Lista de Credenciais e Excluir Lista de Pessoas) na fila imediata...\n")
                            f_log.flush()
                            
                            # 4. Configurar comandos de bloqueio
                            config_options = {
                                "ExcluirListaCredenciais": True,
                                "ExcluirListaPessoas": True
                            }
                            
                            # 5. Criar agendamento imediato
                            novo_agendamento = AgendamentoComando(
                                usuario=f"Sistema (Recorrente Bloqueio #{command.id})",
                                data_hora_execucao=get_local_now().replace(tzinfo=None),
                                comandos=json.dumps(config_options),
                                matriculas=json.dumps(funcionarios),
                                relogios=json.dumps(relogio_list),
                                observacao="Bloqueio de férias",
                                status='Pendente'
                            )
                            db.add(novo_agendamento)
                            db.flush() # Gerar ID do agendamento
                            
                            f_log.write(f" -> Criado agendamento de bloqueio imediato #{novo_agendamento.id} para todos os relógios.\n")
                            f_log.write("Processamento de bloqueio concluído com sucesso.\n")
                            f_log.flush()

            elif command.tipo == 'bloqueio_ferias_acesso':
                f_log.write("Iniciando rotina de Bloquear Férias no Acesso II...\n")
                f_log.flush()
                
                # 1. Obter data de início das férias desejada (hoje)
                hoje = now.date()
                dt_ini_start = datetime.datetime(hoje.year, hoje.month, hoje.day, 0, 0, 0)
                dt_ini_end = datetime.datetime(hoje.year, hoje.month, hoje.day, 23, 59, 59)
                
                f_log.write(f"Filtrando pessoas com Início das Férias em: {hoje.strftime('%d/%m/%Y')}\n")
                f_log.flush()
                
                # 2. Consultar pessoas
                pessoas = db.query(Pessoa).filter(
                    Pessoa.data_inicio_ferias != None,
                    Pessoa.data_inicio_ferias >= dt_ini_start,
                    Pessoa.data_inicio_ferias <= dt_ini_end
                ).all()
                
                if not pessoas:
                    f_log.write("Nenhuma pessoa encontrada com início das férias na data atual.\n")
                    f_log.flush()
                else:
                    f_log.write(f"Encontrados {len(pessoas)} colaboradores para bloqueio no Acesso II:\n")
                    for p in pessoas:
                        f_log.write(f" - Chapa: {p.chapa} | Nome: {p.nome}\n")
                    f_log.write("\n")
                    f_log.flush()
                    
                    # 3. Gerar arquivo CSV (Person Situation = 11, Observation = 'Férias')
                    csv_path = generate_acesso_csv(pessoas, person_situation=11, observation='Férias')
                    f_log.write(f"Arquivo CSV gerado em: {csv_path}\n")
                    f_log.flush()
                    
                    # 4. Executar automação Playwright no sistema Acesso II
                    for line in run_acesso_import(csv_path):
                        f_log.write(fix_utf8_mojibake(line))
                        f_log.flush()

            elif command.tipo == 'desbloqueio_ferias_acesso':
                f_log.write("Iniciando rotina de Desbloquear Férias no Acesso II...\n")
                f_log.flush()
                
                # 1. Obter ontem (D-1)
                ontem = now.date() - datetime.timedelta(days=1)
                dt_fim_start = datetime.datetime(ontem.year, ontem.month, ontem.day, 0, 0, 0)
                dt_fim_end = datetime.datetime(ontem.year, ontem.month, ontem.day, 23, 59, 59)
                
                f_log.write(f"Filtrando pessoas com Fim das Férias em: {ontem.strftime('%d/%m/%Y')}\n")
                f_log.flush()
                
                # 2. Consultar pessoas
                pessoas = db.query(Pessoa).filter(
                    Pessoa.data_fim_ferias != None,
                    Pessoa.data_fim_ferias >= dt_fim_start,
                    Pessoa.data_fim_ferias <= dt_fim_end
                ).all()
                
                if not pessoas:
                    f_log.write("Nenhuma pessoa encontrada com fim das férias na data filtrada.\n")
                    f_log.flush()
                else:
                    f_log.write(f"Encontrados {len(pessoas)} colaboradores para desbloqueio no Acesso II:\n")
                    for p in pessoas:
                        f_log.write(f" - Chapa: {p.chapa} | Nome: {p.nome}\n")
                    f_log.write("\n")
                    f_log.flush()
                    
                    # 3. Gerar arquivo CSV (Person Situation = 10, Observation = "'")
                    csv_path = generate_acesso_csv(pessoas, person_situation=10, observation="'")
                    f_log.write(f"Arquivo CSV gerado em: {csv_path}\n")
                    f_log.flush()
                    
                    # 4. Executar automação Playwright no sistema Acesso II
                    for line in run_acesso_import(csv_path):
                        f_log.write(fix_utf8_mojibake(line))
                        f_log.flush()

            elif command.tipo == 'envio_credenciais_acesso':
                f_log.write("Iniciando rotina de Envio de Credenciais no Acesso II...\n")
                f_log.flush()
                
                # Executar automação Playwright de Envio de Credenciais no Acesso II
                for line in run_envio_credenciais_acesso():
                    f_log.write(fix_utf8_mojibake(line))
                    f_log.flush()

            elif command.tipo == 'bloqueio_desligamento':
                f_log.write("Iniciando rotina de Bloqueio de Desligamento...\n")
                f_log.flush()
                
                # Período de 1 semana anterior (ex: se hoje é 19/08/2026, busca de 12/08/2026 a 18/08/2026)
                hoje = now.date()
                data_fim = hoje - datetime.timedelta(days=1)
                data_inicio = hoje - datetime.timedelta(days=7)
                
                dt_dem_start = datetime.datetime(data_inicio.year, data_inicio.month, data_inicio.day, 0, 0, 0)
                dt_dem_end = datetime.datetime(data_fim.year, data_fim.month, data_fim.day, 23, 59, 59)
                
                f_log.write(f"Filtrando pessoas com Demissão no período de 1 semana anterior: {data_inicio.strftime('%d/%m/%Y')} a {data_fim.strftime('%d/%m/%Y')}\n")
                f_log.flush()
                
                # Consultar pessoas demitidas na data de hoje
                sit_demitido = db.query(Situacao).filter_by(descricao='Demitido').first()
                if sit_demitido:
                    pessoas = db.query(Pessoa).filter(
                        Pessoa.situacao_id == sit_demitido.id,
                        Pessoa.data_demissao != None,
                        Pessoa.data_demissao >= dt_dem_start,
                        Pessoa.data_demissao <= dt_dem_end
                    ).all()
                else:
                    pessoas = db.query(Pessoa).filter(
                        Pessoa.data_demissao != None,
                        Pessoa.data_demissao >= dt_dem_start,
                        Pessoa.data_demissao <= dt_dem_end
                    ).all()
                
                if not pessoas:
                    f_log.write("Nenhuma pessoa encontrada com demissão na data de hoje.\n")
                    f_log.flush()
                else:
                    f_log.write(f"Encontrados {len(pessoas)} colaboradores para bloqueio de desligamento:\n")
                    for p in pessoas:
                        dt_str = p.data_demissao.strftime('%d/%m/%Y') if p.data_demissao else hoje.strftime('%d/%m/%Y')
                        f_log.write(f" - Chapa: {p.chapa} | Nome: {p.nome} | Data Demissão: {dt_str}\n")
                    f_log.write("\n")
                    f_log.flush()
                    
                    funcionarios = [int(p.chapa) for p in pessoas if p.chapa and str(p.chapa).isdigit()]
                    
                    # 1º PASSO: Exclusão nos relógios de ponto (Kairos)
                    if not funcionarios:
                        f_log.write("1º PASSO: Nenhuma chapa numérica válida para bloqueio nos relógios.\n\n")
                        f_log.flush()
                    else:
                        f_log.write("1º PASSO: Buscando relógios e executando exclusão direta no Kairos...\n")
                        f_log.flush()
                        
                        relogios = fetch_clocks()
                        relogio_list = []
                        if relogios:
                            for r in relogios:
                                num = r.get('RelogioNumero')
                                if num is not None:
                                    try:
                                        relogio_list.append(int(num))
                                    except ValueError:
                                        pass

                        relogio_list = filter_active_clock_ids(relogio_list)
                        if not relogio_list:
                            f_log.write("Nenhum relógio ativo válido encontrado para envio de bloqueio.\n\n")
                            f_log.flush()
                        else:
                            f_log.write(f"Relógios ativos encontrados ({len(relogio_list)}): {relogio_list}\n")
                            f_log.write("Disparando comando de exclusão nos relógios...\n")
                            f_log.flush()
                            
                            config_options = {
                                "ExcluirListaCredenciais": True,
                                "ExcluirListaPessoas": True
                            }
                            
                            # Buscar dados dos crachás ANTES de marcar como desligado na API Kairos
                            crachas_sucesso = []
                            pesquisa_falha = []
                            for cracha in funcionarios:
                                res = fetch_cracha(cracha)
                                if res.get('sucesso'):
                                    crachas_sucesso.append(res)
                                else:
                                    pesquisa_falha.append(res)
                            
                            if crachas_sucesso:
                                cracha_list = [c.get('cracha') for c in crachas_sucesso]
                                mapped_clock_ids = list(dict.fromkeys([33 if cid == 35 else 34 if cid == 36 else cid for cid in relogio_list]))
                                schedule_result = schedule_commands(cracha_list, config_options, mapped_clock_ids)
                                
                                novo_agendamento = AgendamentoComando(
                                    usuario=f"Sistema (Recorrente Desligamento #{command.id})",
                                    data_hora_execucao=get_local_now().replace(tzinfo=None),
                                    comandos=json.dumps(config_options),
                                    matriculas=json.dumps(cracha_list),
                                    relogios=json.dumps(mapped_clock_ids),
                                    observacao="Desligamento",
                                    status='Executado' if schedule_result.get('sucesso') else 'Erro',
                                    resultado=schedule_result.get('mensagem', 'Comando agendado com sucesso')
                                )
                                db.add(novo_agendamento)
                                db.flush()

                                # Gerar arquivos de sucesso (PDF) e falhas (TXT) para exibição na página de Comandos Agendados
                                try:
                                    sucesso_f, falha_f = generate_reports_for_job(novo_agendamento, pesquisa_falha, crachas_sucesso, config_options, mapped_clock_ids, app.root_path)
                                    novo_agendamento.sucesso_file = sucesso_f
                                    novo_agendamento.falha_file = falha_f
                                    db.flush()
                                except Exception as r_err:
                                    print(f"[RECORRENTE DESLIGAMENTO] Erro ao gerar relatórios PDF/TXT: {r_err}")

                                f_log.write(f" -> Comando enviado nos relógios com sucesso. Agendamento #{novo_agendamento.id} registrado.\n\n")
                            else:
                                f_log.write(f" -> Falha ao buscar crachás nos relógios: {pesquisa_falha}\n\n")
                            f_log.flush()
                    
                    # 2º PASSO: Bloqueio no Acesso II via Playwright
                    f_log.write("2º PASSO: Gerando arquivo CSV e executando automação no Acesso II...\n")
                    f_log.flush()
                    
                    obs_func = lambda p_item: f"Desligado {getattr(p_item, 'data_demissao').strftime('%d/%m/%Y')}" if getattr(p_item, 'data_demissao', None) else f"Desligado {data_fim.strftime('%d/%m/%Y')}"
                    
                    csv_path = generate_acesso_csv(pessoas, person_situation=11, observation=obs_func)
                    f_log.write(f"Arquivo CSV de desligamento gerado em: {csv_path}\n")
                    f_log.flush()
                    
                    for line in run_acesso_import(csv_path):
                        f_log.write(fix_utf8_mojibake(line))
                        f_log.flush()
                    f_log.write("\n")
                    
                    # Pausa de 60 segundos recomendada entre a automação e o desligamento final
                    f_log.write("⏳ Aguardando 60 segundos antes da execução do 3º PASSO...\n")
                    f_log.flush()
                    time.sleep(60)
                    
                    # 3º PASSO (ÚLTIMO): Marcação de desligamento na API Kairos
                    f_log.write("3º PASSO: Executando marcação final de desligamento na API Kairos...\n")
                    f_log.flush()
                    for p in pessoas:
                        chapa = p.chapa
                        if chapa:
                            dt_dem = p.data_demissao or hoje
                            data_desligamento = dt_dem.strftime('%Y/%m/%d')
                            f_log.write(f" -> Processando desligamento para chapa {chapa} (Data: {data_desligamento})...\n")
                            f_log.flush()
                            result = fetch_cracha(chapa)
                            if result.get('sucesso'):
                                dismiss_result = dismiss_employee(result, data_desligamento)
                                if dismiss_result.get('sucesso'):
                                    f_log.write(f"    ✅ Desligamento efetuado na API Kairos com sucesso.\n")
                                else:
                                    f_log.write(f"    ❌ Falha no desligamento na API Kairos: {dismiss_result.get('mensagem')}\n")
                            else:
                                f_log.write(f"    ❌ Consulta do crachá falhou (já desligado ou erro): {result.get('mensagem')}\n")
                            f_log.flush()

            f_log.write(f"\n--- FIM DA EXECUÇÃO EM {get_local_now().strftime('%d/%m/%Y %H:%M:%S')} ---\n")

        command.log_file = log_filename
        db.commit()

        novo_log = Log(
            user_id=None,
            username=executed_by_user,
            action=f"Executou comando recorrente #{command.id} ({command.tipo}) com sucesso para todos os relógios"
        )
        db.add(novo_log)
        db.commit()

        if getattr(command, 'enviar_email', False):
            emails_to_send = []
            if getattr(command, 'emails_destino', None):
                raw_emails = command.emails_destino.replace(';', ',').split(',')
                emails_to_send = [e.strip() for e in raw_emails if e.strip()]
                
            if not emails_to_send:
                creator = db.query(User).filter(User.username == command.usuario).first()
                if creator and creator.email:
                    emails_to_send = [creator.email]
                    
            if emails_to_send:
                enviar_email_log(
                    recorrente_id=command.id,
                    tipo=command.tipo,
                    data_hora_str=now.strftime('%d/%m/%Y %H:%M:%S'),
                    log_filepath=log_filepath,
                    destinatario_email=emails_to_send
                )
        return True
    except Exception as aut_err:
        print(f"[AGENDAMENTO WORKER] Erro na execução de recorrente #{command_id}: {aut_err}")
        if log_filepath:
            try:
                with open(log_filepath, 'a', encoding='utf-8') as f_log:
                    f_log.write(f"\n❌ ERRO NA EXECUÇÃO: {str(aut_err)}\n")
            except:
                pass
        
        try:
            if 'command' in locals() and command:
                if log_filename:
                    command.log_file = log_filename
                db.commit()

                novo_log = Log(
                    user_id=None,
                    username=executed_by_user,
                    action=f"Falha ao rodar comando recorrente #{command.id} ({command.tipo}): {str(aut_err)}"
                )
                db.add(novo_log)
                db.commit()
        except:
            pass
        return False
    finally:
        db.close()


def process_scheduled_commands_worker():
    """
    Worker em segundo plano para executar comandos de relógio agendados no momento correto.
    """
    while True:
        try:
            time.sleep(15)
            db = get_db_session()
            now = get_local_now()
            now_naive = now.replace(tzinfo=None)

            pending_jobs = db.query(AgendamentoComando).filter(
                AgendamentoComando.status == 'Pendente',
                AgendamentoComando.data_hora_execucao <= now_naive
            ).order_by(AgendamentoComando.data_hora_execucao.asc(), AgendamentoComando.id.asc()).all()

            for job in pending_jobs:
                job.status = 'Executando'
                db.commit()

                try:
                    comandos_obj = json.loads(job.comandos)
                    relogio_list = filter_active_clock_ids(json.loads(job.relogios))
                    matriculas_list = json.loads(job.matriculas)
                    funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]

                    if not relogio_list:
                        job.status = 'Erro'
                        job.resultado = 'Todos os relógios deste agendamento pertencem a grupos desativados.'
                        db.commit()
                        continue

                    if not funcionarios:
                        job.status = 'Erro'
                        job.resultado = 'Nenhum funcionário válido encontrado.'
                        db.commit()
                        continue

                    pesquisa_falha = []
                    crachas_sucesso = []

                    for cracha in funcionarios:
                        result = fetch_cracha(cracha)
                        if not result.get('sucesso'):
                            pesquisa_falha.append(result)
                        else:
                            crachas_sucesso.append(result)
                            if result.get('semTemplates'):
                                pesquisa_falha.append({
                                    'cracha': result.get('cracha'),
                                    'nome': result.get('nome'),
                                    'sucesso': False,
                                    'mensagem': result.get('mensagem', 'Não possui Biometria')
                                })

                    if crachas_sucesso:
                        cracha_list = [c.get('cracha') for c in crachas_sucesso]
                        # Mapeia IDs de banco de dados/URL (35, 36) para os números de relógio reais da API (33, 34) e remove duplicatas
                        mapped_clock_ids = list(dict.fromkeys([33 if cid == 35 else 34 if cid == 36 else cid for cid in relogio_list]))
                        schedule_result = schedule_commands(cracha_list, comandos_obj, mapped_clock_ids)
                        if schedule_result.get('sucesso'):
                            job.status = 'Executado'
                            job.resultado = f"Executado com sucesso para {len(crachas_sucesso)} colaboradores em {len(mapped_clock_ids)} relógios."
                            if pesquisa_falha:
                                job.resultado += f" ({len(pesquisa_falha)} falhas/sem biometria)"
                        else:
                            job.status = 'Erro'
                            job.resultado = schedule_result.get('mensagem', 'Erro ao agendar comandos no Kairos')
                    else:
                        job.status = 'Erro'
                        job.resultado = f"Falha na consulta dos crachás ({len(pesquisa_falha)} erros)."

                    # Gerar arquivos de sucesso (PDF) e falha (TXT) automaticamente
                    try:
                        mapped_clock_ids = list(dict.fromkeys([33 if cid == 35 else 34 if cid == 36 else cid for cid in relogio_list]))
                        sucesso_f, falha_f = generate_reports_for_job(job, pesquisa_falha, crachas_sucesso, comandos_obj, mapped_clock_ids, app.root_path)
                        job.sucesso_file = sucesso_f
                        job.falha_file = falha_f
                    except Exception as r_err:
                        print(f"[AGENDAMENTO WORKER] Erro ao gerar arquivos: {r_err}")

                except Exception as ex:
                    job.status = 'Erro'
                    job.resultado = f"Exceção durante a execução: {str(ex)}"

                db.commit()
                time.sleep(2)  # Pausa de segurança entre execuções de agendamentos para não sobrecarregar a API do Kairos

            # --- PROCESSAMENTO DOS COMANDOS RECORRENTES ---
            try:
                recurrent_jobs = db.query(ComandoRecorrente).all()
                for command in recurrent_jobs:
                    if now.date() >= command.data_inicio.date():
                        now_time_str = now.strftime('%H:%M')
                        if now_time_str >= command.hora_execucao:
                            ja_disparado = False
                            if command.ultimo_disparo:
                                ja_disparado = command.ultimo_disparo.date() == now.date()
                            
                            if not ja_disparado:
                                # Checar se a frequência é semanal e se hoje é um dos dias da semana selecionados
                                freq = getattr(command, 'frequencia', 'diario') or 'diario'
                                if freq == 'semanal':
                                    dias_str = getattr(command, 'dias_semana', '') or ''
                                    dias_permitidos = [int(d.strip()) for d in dias_str.split(',') if d.strip().isdigit()]
                                    # Python weekday(): 0=Segunda, 1=Terça, 2=Quarta, 3=Quinta, 4=Sexta, 5=Sábado, 6=Domingo
                                    if now.weekday() not in dias_permitidos:
                                        continue

                                # Dispara a execução utilizando a função unificada
                                execute_recurrent_command(command.id, "Sistema (Recorrente)")
            except Exception as rec_err:
                print(f"[AGENDAMENTO WORKER] Erro no processamento de recorrentes: {rec_err}")

            db.close()
        except Exception as e:
            print(f"[AGENDAMENTO WORKER] Erro no loop: {e}")

def generate_reports_for_job(job, pesquisa_falha, crachas_sucesso, comandos_obj, relogio_list, app_root):
    sucesso_file_name = None
    falha_file_name = None

    if pesquisa_falha:
        log_file_name = f'falha_agendamento_{job.id}.txt'
        normalized = []
        for p in pesquisa_falha:
            normalized.append({
                'cracha': p.get('cracha'),
                'nome': p.get('nome'),
                'sucesso': p.get('sucesso', False),
                'mensagem': p.get('mensagem', ''),
                'dataDesligamento': p.get('dataDesligamento')
            })
        file_path = os.path.join(app_root, 'static', 'documents', log_file_name)
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(normalized, f, indent=2, ensure_ascii=False)
        falha_file_name = f'documents/{log_file_name}'

    if crachas_sucesso:
        if isinstance(comandos_obj, list):
            cmds_dict = {c: True for c in comandos_obj}
        elif isinstance(comandos_obj, dict):
            cmds_dict = comandos_obj
        else:
            cmds_dict = {'Comando': True}

        cabecalho = generate_cabecalho_arquivo(relogio_list, cmds_dict)
        sucesso_file_name_raw = f'sucesso_agendamento_{job.id}.pdf'
        sucesso_content = [f"Crachá: {c.get('cracha')}, Nome: {c.get('nome')}" for c in crachas_sucesso]
        pdf_path = os.path.join(app_root, 'static', 'documents', sucesso_file_name_raw)
        generate_pdf_report(pdf_path, cabecalho, sucesso_content)
        sucesso_file_name = f'documents/{sucesso_file_name_raw}'

    return sucesso_file_name, falha_file_name

# Iniciar thread do worker de agendamento em segundo plano
try:
    agendamento_worker_thread = threading.Thread(target=process_scheduled_commands_worker, daemon=True)
    agendamento_worker_thread.start()
except Exception as t_err:
    print(f"Erro ao iniciar thread de agendamento: {t_err}")

@app.route('/api/agendamento_comandos/criar', methods=['POST'])
@permission_required('envio_comando')
def api_agendamento_comandos_criar():
    try:
        if request.is_json:
            data = request.json
            data_hora_str = data.get('data_hora_execucao')
            comandos_val = data.get('comandos', {})
            comandos_str = json.dumps(comandos_val) if isinstance(comandos_val, dict) else str(comandos_val)
            relogios_val = data.get('relogios', [])
            relogios_str = json.dumps(relogios_val) if isinstance(relogios_val, list) else str(relogios_val)
            matriculas_val = data.get('matriculas', [])
            if isinstance(matriculas_val, list):
                funcionarios = [int(m) for m in matriculas_val if str(m).isdigit()]
            else:
                try:
                    m_list = json.loads(matriculas_val)
                    funcionarios = [int(m) for m in m_list if str(m).isdigit()]
                except Exception:
                    funcionarios = []
        else:
            data_hora_str = request.form.get('data_hora_execucao')
            comandos_str = request.form.get('comandos', '{}')
            relogios_str = request.form.get('relogios', '[]')
            matriculas_str = request.form.get('matriculas', '')

            funcionarios = []
            if matriculas_str:
                matriculas_list = json.loads(matriculas_str)
                funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]
            elif 'arquivo' in request.files:
                file = request.files['arquivo']
                if file.filename != '':
                    content = file.read().decode('utf-8')
                    linhas = content.split('\n')
                    for linha in linhas:
                        linha = linha.strip()
                        if linha and linha.isdigit():
                            funcionarios.append(int(linha))

        if not data_hora_str:
            return jsonify({'sucesso': False, 'mensagem': 'Data e hora são obrigatórias.'}), 400

        try:
            dt_exec = datetime.datetime.fromisoformat(data_hora_str)
        except ValueError:
            return jsonify({'sucesso': False, 'mensagem': 'Formato de data e hora inválido.'}), 400

        if not funcionarios:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhuma matrícula válida informada.'}), 400

        try:
            relogio_list = filter_active_clock_ids(json.loads(relogios_str))
        except Exception:
            relogio_list = []
        if not relogio_list:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum relógio ativo selecionado (os relógios informados estão em grupos desativados).'}), 400
        relogios_str = json.dumps(relogio_list)

        if request.is_json:
            observacao = data.get('observacao', '').strip()
        else:
            observacao = request.form.get('observacao', '').strip()

        db = get_db_session()
        novo_agendamento = AgendamentoComando(
            usuario=session.get('username', 'Admin'),
            data_hora_execucao=dt_exec,
            comandos=comandos_str,
            matriculas=json.dumps(funcionarios),
            relogios=relogios_str,
            observacao=observacao if observacao else None,
            status='Pendente'
        )
        db.add(novo_agendamento)
        db.commit()
        log_action(f"Criou agendamento #{novo_agendamento.id} de comandos para {dt_exec.strftime('%d/%m/%Y %H:%M')}")
        db.close()

        return jsonify({'sucesso': True, 'mensagem': 'Agendamento registrado com sucesso.'})
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar agendamento: {str(e)}'}), 500

@app.route('/api/agendamento_comandos/criar_por_local', methods=['POST'])
@permission_required('envio_comando')
def api_agendamento_comandos_criar_por_local():
    try:
        data = request.json
        location = data.get('location')
        crachas = data.get('crachas', [])
        data_hora_str = data.get('data_hora_execucao')

        if not location or not crachas:
            return jsonify({'sucesso': False, 'mensagem': 'Local e lista de crachás são obrigatórios.'}), 400

        if not data_hora_str:
            return jsonify({'sucesso': False, 'mensagem': 'Data e hora são obrigatórias.'}), 400

        try:
            dt_exec = datetime.datetime.fromisoformat(data_hora_str)
        except ValueError:
            return jsonify({'sucesso': False, 'mensagem': 'Formato de data e hora inválido.'}), 400

        clock_groups = get_clock_groups(for_records=False, include_inactive=False)
        clock_ids = clock_groups.get(location, [])
        if not clock_ids:
            return jsonify({'sucesso': False, 'mensagem': f'Local {location} não encontrado ou está desativado nos grupos de relógios.'}), 400

        comandos_dict = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }

        observacao = data.get('observacao', '').strip() if data.get('observacao') else None

        db = get_db_session()
        novo_agendamento = AgendamentoComando(
            usuario=session.get('username', 'Admin'),
            data_hora_execucao=dt_exec,
            comandos=json.dumps(comandos_dict),
            matriculas=json.dumps(crachas),
            relogios=json.dumps(clock_ids),
            observacao=observacao,
            status='Pendente'
        )
        db.add(novo_agendamento)
        db.commit()
        log_action(f"Criou agendamento #{novo_agendamento.id} de comandos para local {location}")
        db.close()

        return jsonify({'sucesso': True, 'mensagem': f'Agendamento registrado com sucesso para o local {location}.'})
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar agendamento: {str(e)}'}), 500

@app.route('/api/agendamento_comandos/listar', methods=['GET'])
@permission_required('envio_comando')
def api_agendamento_comandos_listar():
    db = get_db_session()
    try:
        matricula = request.args.get('matricula', '').strip()
        start_date = request.args.get('start_date', '').strip()
        end_date = request.args.get('end_date', '').strip()
        observacao = request.args.get('observacao', '').strip()
        limit_param = request.args.get('limit', '').strip()

        query = db.query(AgendamentoComando)
        has_filter = bool(matricula or start_date or end_date or observacao)

        if start_date:
            try:
                dt_start = datetime.datetime.strptime(start_date, '%Y-%m-%d')
                query = query.filter(AgendamentoComando.data_hora_execucao >= dt_start)
            except ValueError:
                pass

        if end_date:
            try:
                dt_end = datetime.datetime.strptime(end_date, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                query = query.filter(AgendamentoComando.data_hora_execucao <= dt_end)
            except ValueError:
                pass

        if observacao:
            query = query.filter(AgendamentoComando.observacao.ilike(f"%{observacao}%"))

        if matricula:
            query = query.filter(AgendamentoComando.matriculas.ilike(f"%{matricula}%"))

        query = query.order_by(AgendamentoComando.data_hora_execucao.desc(), AgendamentoComando.id.desc())

        if limit_param.isdigit():
            query = query.limit(int(limit_param))
        elif not has_filter:
            query = query.limit(40)

        agendamentos = query.all()
        lista = []
        clock_groups_map = get_clock_groups(for_records=True)
        for a in agendamentos:
            try:
                cmds_dict = json.loads(a.comandos)
                cmds_names = [k for k, v in cmds_dict.items() if v]
                cmds_str = ", ".join(cmds_names) if cmds_names else "-"
            except Exception:
                cmds_str = a.comandos

            try:
                mats = json.loads(a.matriculas)
                qtd_mats = len(mats)
            except Exception:
                mats = []
                qtd_mats = 0

            try:
                rels = json.loads(a.relogios)
                qtd_rels = len(rels)
                
                # Mapear locais de ponto correspondentes aos relógios
                grupos_associados = []
                for grupo_nome, grupo_ids in clock_groups_map.items():
                    if any(rid in grupo_ids for rid in rels):
                        grupos_associados.append(grupo_nome)
                locais_str = ", ".join(sorted(grupos_associados)) if grupos_associados else "-"
            except Exception:
                qtd_rels = 0
                locais_str = "-"

            lista.append({
                'id': a.id,
                'usuario': a.usuario,
                'data_hora_execucao': a.data_hora_execucao.strftime('%d/%m/%Y %H:%M'),
                'comandos_str': cmds_str,
                'qtd_matriculas': qtd_mats,
                'matriculas': mats,
                'qtd_relogios': qtd_rels,
                'locais_ponto': locais_str,
                'observacao': a.observacao or '-',
                'status': a.status,
                'resultado': a.resultado,
                'sucesso_file': a.sucesso_file,
                'falha_file': a.falha_file,
                'created_at': a.created_at.strftime('%d/%m/%Y %H:%M') if a.created_at else ''
            })

        return jsonify({'sucesso': True, 'agendamentos': lista})
    finally:
        db.close()

@app.route('/api/agendamento_comandos/remover/<int:id>', methods=['POST'])
@permission_required('envio_comando')
def api_agendamento_comandos_remover(id):
    db = get_db_session()
    try:
        agendamento = db.query(AgendamentoComando).get(id)
        if not agendamento:
            return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}), 404

        if agendamento.status != 'Pendente':
            return jsonify({'sucesso': False, 'mensagem': 'Apenas agendamentos com status Pendente podem ser removidos.'}), 400

        db.delete(agendamento)
        db.commit()
        log_action(f"Removeu agendamento #{id} de comandos")
        return jsonify({'sucesso': True, 'mensagem': 'Agendamento removido com sucesso.'})
    finally:
        db.close()

@app.route('/api/agendamento_comandos/gerar_arquivos/<int:id>', methods=['POST'])
@permission_required('envio_comando')
def api_agendamento_comandos_gerar_arquivos(id):
    db = get_db_session()
    try:
        job = db.query(AgendamentoComando).get(id)
        if not job:
            return jsonify({'sucesso': False, 'mensagem': 'Agendamento não encontrado.'}), 404

        static_dir = os.path.join(app.root_path, 'static')
        sucesso_exists = job.sucesso_file and os.path.exists(os.path.join(static_dir, job.sucesso_file))
        falha_exists = job.falha_file and os.path.exists(os.path.join(static_dir, job.falha_file))

        if sucesso_exists or falha_exists:
            return jsonify({
                'sucesso': True,
                'sucesso_file': job.sucesso_file if sucesso_exists else None,
                'falha_file': job.falha_file if falha_exists else None,
                'mensagem': 'Arquivos já gerados.'
            })

        try:
            comandos_obj = json.loads(job.comandos)
            relogio_list = json.loads(job.relogios)
            matriculas_list = json.loads(job.matriculas)
            funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]
        except Exception as err:
            return jsonify({'sucesso': False, 'mensagem': f'Erro ao ler dados do agendamento: {err}'}), 400

        pesquisa_falha = []
        crachas_sucesso = []

        for cracha in funcionarios:
            result = fetch_cracha(cracha)
            if not result.get('sucesso'):
                pesquisa_falha.append(result)
            else:
                crachas_sucesso.append(result)
                if result.get('semTemplates'):
                    pesquisa_falha.append({
                        'cracha': result.get('cracha'),
                        'nome': result.get('nome'),
                        'sucesso': False,
                        'mensagem': result.get('mensagem', 'Não possui Biometria')
                    })

        sucesso_file, falha_file = generate_reports_for_job(job, pesquisa_falha, crachas_sucesso, comandos_obj, relogio_list, app.root_path)
        job.sucesso_file = sucesso_file
        job.falha_file = falha_file
        db.commit()

        return jsonify({
            'sucesso': True,
            'sucesso_file': job.sucesso_file,
            'falha_file': job.falha_file,
            'mensagem': 'Arquivos gerados com sucesso.'
        })
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao gerar arquivos: {str(e)}'}), 500
    finally:
        db.close()

@app.route('/api/envio_comando/associar', methods=['POST'])
@permission_required('envio_comando')
def api_envio_comando_associar():
    try:
        relogios_str = request.form.get('relogios', '[]')
        matriculas_str = request.form.get('matriculas', '')
        
        relogio_list = filter_active_clock_ids(json.loads(relogios_str))
        if not relogio_list:
            return jsonify({'sucesso': False, 'mensagem': "Nenhum relógio ativo selecionado (os relógios informados pertencem a grupos desativados)."}), 400
            
        comandos_list = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }
        
        pesquisa_falha = []
        crachas_sucesso = []
        associacao_falha = []
        falha_file_name = None
        funcionarios = []
        
        if matriculas_str:
            matriculas_list = json.loads(matriculas_str)
            funcionarios = [int(m) for m in matriculas_list if str(m).isdigit()]
        elif 'arquivo' in request.files:
            file = request.files['arquivo']
            if file.filename != '':
                content = file.read().decode('utf-8')
                linhas = content.split('\n')
                for linha in linhas:
                    linha = linha.strip()
                    if linha and linha.isdigit():
                        funcionarios.append(int(linha))
                        
        for cracha in funcionarios:
            result = fetch_cracha(cracha)
            if not result.get('sucesso'):
                pesquisa_falha.append(result)
            else:
                crachas_sucesso.append(result)
                if result.get('semTemplates'):
                    pesquisa_falha.append({
                        'cracha': result.get('cracha'),
                        'nome': result.get('nome'),
                        'sucesso': False,
                        'mensagem': result.get('mensagem', 'Não possui Biometria'),
                        'dataDesligamento': result.get('dataDesligamento')
                    })
                    
        if not crachas_sucesso:
            return jsonify({'sucesso': False, 'mensagem': "Nenhum crachá válido encontrado para processamento."})
            
        cracha_list = [c.get('cracha') for c in crachas_sucesso]
        
        unassociate_clocks(cracha_list, relogio_list)
        associacao_sucesso = associate_clocks(cracha_list, relogio_list)
        
        if not associacao_sucesso.get('sucesso'):
            associacao_falha.append({'mensagem': associacao_sucesso.get('mensagem')})
            
        if pesquisa_falha:
            log_file_name = 'falha_consulta.txt'
            normalized = []
            for p in pesquisa_falha:
                normalized.append({
                    'cracha': p.get('cracha'),
                    'nome': p.get('nome'),
                    'sucesso': p.get('sucesso', False),
                    'mensagem': p.get('mensagem', ''),
                    'dataDesligamento': p.get('dataDesligamento')
                })
            with open(os.path.join(app.root_path, 'static', 'documents', log_file_name), 'w', encoding='utf-8') as f:
                json.dump(normalized, f, indent=2, ensure_ascii=False)
            falha_file_name = f'documents/{log_file_name}'
            
        if crachas_sucesso:
            cabecalho = generate_cabecalho_arquivo(relogio_list, comandos_list)
            sucesso_content = [f"Crachá: {c.get('cracha')}, Nome: {c.get('nome')}" for c in crachas_sucesso]
            sucesso_file_name = 'sucesso_associacao.pdf'
            generate_pdf_report(os.path.join(app.root_path, 'static', 'documents', sucesso_file_name), cabecalho, sucesso_content)
        
        if associacao_falha:
             with open(os.path.join(app.root_path, 'static', 'documents', 'falhas_associacao.json'), 'w', encoding='utf-8') as f:
                json.dump(associacao_falha, f, indent=2, ensure_ascii=False)
                
        response_payload = {
            'sucesso': True,
            'mensagem': 'Processamento concluído.',
            'detalhes': {
                'crachasProcessados': len(cracha_list),
                'falhasPesquisa': len(pesquisa_falha),
                'falhasAssociacao': len(associacao_falha)
            },
            'sucessoFileName': 'documents/sucesso_associacao.pdf'
        }
        
        if falha_file_name:
            response_payload['falhaFileName'] = falha_file_name
            
        log_action(f"Associados relógios para {len(cracha_list)} funcionários")
        return jsonify(response_payload)
        
    except Exception as e:
        print(f"Erro ao processar crachás: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/envio_comando/desligar', methods=['POST'])
@permission_required('envio_comando')
def api_envio_comando_desligar():
    try:
        if 'arquivo' not in request.files:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum arquivo enviado.'}), 400
            
        file = request.files['arquivo']
        if file.filename == '':
             return jsonify({'sucesso': False, 'mensagem': 'Arquivo inválido.'}), 400
             
        content = file.read().decode('utf-8')
        linhas = [linha.strip() for linha in content.split('\n') if linha.strip()]
        
        cracha_list = []
        for linha in linhas:
            if len(linha) >= 19:
                cracha = linha[0:11]
                dia = linha[11:13]
                mes = linha[13:15]
                ano = linha[15:19]
                data_desligamento = f"{ano}/{mes}/{dia}"
                cracha_list.append({"Cracha": cracha, "DataDesligamento": data_desligamento})
                
        crachas_sucesso = []
        crachas_falha = []
        
        for item in cracha_list:
            cracha = item["Cracha"]
            data_desligamento = item["DataDesligamento"]
            
            result = fetch_cracha(cracha)
            if result.get('sucesso'):
                if result.get('semTemplates'):
                    crachas_falha.append({
                        "cracha": result.get('cracha'),
                        "nome": result.get('nome'),
                        "mensagem": result.get('mensagem', 'Não possui Biometria')
                    })
                
                dismiss_result = dismiss_employee(result, data_desligamento)
                if dismiss_result.get('sucesso'):
                    data_formatada = "/".join(data_desligamento.split("/")[::-1])
                    crachas_sucesso.append({
                        "cracha": result.get("cracha"),
                        "nome": result.get("nome"),
                        "dataDesligamento": data_formatada
                    })
                else:
                    crachas_falha.append({
                        "cracha": result.get("cracha"),
                        "nome": result.get("nome"),
                        "mensagem": dismiss_result.get("mensagem")
                    })
            else:
                 crachas_falha.append({
                     "cracha": cracha,
                     "nome": "Desconhecido",
                     "mensagem": result.get("mensagem")
                 })
                 
        sucesso_file_name = None
        falha_file_name = None
        
        if crachas_sucesso:
            sucesso_file_name = 'sucesso_desligamento.pdf'
            sucesso_content = [f"Crachá: {c.get('cracha')}, Nome: {c.get('nome')}, Data de Desligamento: {c.get('dataDesligamento')}" for c in crachas_sucesso]
            generate_pdf_report(os.path.join(app.root_path, 'static', 'documents', sucesso_file_name), "Funcionários Desligados\n\n", sucesso_content)
            sucesso_file_name = f'documents/{sucesso_file_name}'
            
        if crachas_falha:
            falha_file_name = 'falha_desligamento.json'
            with open(os.path.join(app.root_path, 'static', 'documents', falha_file_name), 'w', encoding='utf-8') as f:
                json.dump(crachas_falha, f, indent=2, ensure_ascii=False)
            falha_file_name = f'documents/{falha_file_name}'
                
        log_action(f"Processado desligamento de {len(cracha_list)} funcionários")
        return jsonify({
            'sucesso': True,
            'mensagem': 'Processamento de desligamento concluído.',
            'processados': len(cracha_list),
            'sucessoFileName': sucesso_file_name,
            'falhaFileName': falha_file_name
        })
        
        
    except Exception as e:
        print(f"Erro ao processar desligamento: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/automacao/stream', methods=['GET'])
@permission_required('envio_comando')
def api_automacao_stream():
    tipo = request.args.get('tipo', 'ponteiro')
    data_val = request.args.get('data')
    relogios_str = request.args.get('relogios', '[]')
    
    # Process date format (from HTML5 date input YYYY-MM-DD to dimepkairos format DD/MM/YYYY)
    data_personalizada = None
    if data_val:
        try:
            dt = datetime.datetime.strptime(data_val, '%Y-%m-%d')
            data_personalizada = dt.strftime('%d/%m/%Y')
        except ValueError:
            data_personalizada = data_val

    try:
        relogio_ids = json.loads(relogios_str)
        if not isinstance(relogio_ids, list):
            relogio_ids = None
    except Exception:
        relogio_ids = None

    log_action(f"Executou comando de automação '{tipo}' para os relógios: {relogio_ids}")

    def generate_events():
        try:
            for log_line in run_relogio_automation(tipo, data_personalizada, relogio_ids):
                # Send the line clean or wrapped in event stream format
                yield f"data: {log_line.strip()}\n\n"
        except Exception as err:
            yield f"data: ❌ Erro na transmissão do log: {str(err)}\n\n"

    response = Response(stream_with_context(generate_events()), mimetype='text/event-stream')
    response.headers['Cache-Control'] = 'no-cache'
    response.headers['X-Accel-Buffering'] = 'no'
    return response

@app.route('/api/envio_comando_por_local', methods=['POST'])
@permission_required('envio_comando')
def api_envio_comando_por_local():
    try:
        data = request.json
        location = data.get('location')
        crachas = data.get('crachas', [])

        if not location or not crachas:
            return jsonify({'sucesso': False, 'mensagem': 'Local e lista de crachás são obrigatórios.'}), 400

        clock_groups = get_clock_groups(for_records=False, include_inactive=False)
        clock_ids = clock_groups.get(location, [])
        if not clock_ids:
            return jsonify({'sucesso': False, 'mensagem': f'Local {location} não encontrado ou está desativado nos grupos de relógios.'}), 400

        config_options = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }

        observacao = data.get('observacao', '').strip() if data.get('observacao') else None

        db = get_db_session()
        novo_agendamento = AgendamentoComando(
            usuario=session.get('username', 'Admin'),
            data_hora_execucao=get_local_now().replace(tzinfo=None),
            comandos=json.dumps(config_options),
            matriculas=json.dumps(crachas),
            relogios=json.dumps(clock_ids),
            observacao=observacao,
            status='Pendente'
        )
        db.add(novo_agendamento)
        db.commit()
        log_action(f"Criou agendamento imediato #{novo_agendamento.id} de comandos por local {location}")
        db.close()

        return jsonify({
            'sucesso': True,
            'mensagem': f'Comandos agendados na fila de execução imediata para o local {location}.',
            'agendamento_id': novo_agendamento.id
        })

    except Exception as e:
        print(f"Erro no processamento por local: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/envio_comando_todos_locais', methods=['POST'])
@permission_required('envio_comando')
def api_envio_comando_todos_locais():
    try:
        data = request.json
        grupos = data.get('grupos', {})
        observacao_val = data.get('observacao', '').strip() if data.get('observacao') else None
        observacao = observacao_val if observacao_val else None

        if not grupos or not isinstance(grupos, dict):
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum grupo de locais fornecido.'}), 400

        config_options = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }

        clock_groups = get_clock_groups(for_records=False, include_inactive=False)
        db = get_db_session()
        agendamentos_criados = []

        for grupo_nome, crachas in grupos.items():
            if not crachas:
                continue
            clock_ids = clock_groups.get(grupo_nome, [])
            if not clock_ids:
                continue

            novo_agendamento = AgendamentoComando(
                usuario=session.get('username', 'Admin'),
                data_hora_execucao=get_local_now().replace(tzinfo=None),
                comandos=json.dumps(config_options),
                matriculas=json.dumps(crachas),
                relogios=json.dumps(clock_ids),
                observacao=observacao,
                status='Pendente'
            )
            db.add(novo_agendamento)
            db.commit()
            agendamentos_criados.append(novo_agendamento.id)
            log_action(f"Criou agendamento imediato #{novo_agendamento.id} de comandos por local {grupo_nome}")

        db.close()

        if not agendamentos_criados:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum agendamento gerado (locais desativados, sem relógios ou sem crachás válidos).'}), 400

        return jsonify({
            'sucesso': True,
            'mensagem': f'Comandos agendados na fila de execução imediata para todos os {len(agendamentos_criados)} locais com sucesso.'
        })

    except Exception as e:
        print(f"Erro no processamento de todos os locais: {e}")
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao processar: {str(e)}'}), 500

@app.route('/api/agendamento_comandos/criar_todos_locais', methods=['POST'])
@permission_required('envio_comando')
def api_agendamento_comandos_criar_todos_locais():
    try:
        data = request.json
        grupos = data.get('grupos', {})
        data_hora_str = data.get('data_hora_execucao')
        observacao_val = data.get('observacao', '').strip() if data.get('observacao') else None
        observacao = observacao_val if observacao_val else None

        if not grupos or not isinstance(grupos, dict):
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum grupo de locais fornecido.'}), 400

        if not data_hora_str:
            return jsonify({'sucesso': False, 'mensagem': 'Data e hora são obrigatórias.'}), 400

        try:
            dt_exec = datetime.datetime.fromisoformat(data_hora_str)
        except ValueError:
            return jsonify({'sucesso': False, 'mensagem': 'Formato de data e hora inválido.'}), 400

        comandos_dict = {
            'EnviarListaCredenciais': True,
            'EnviarListaTemplate': True
        }

        clock_groups = get_clock_groups(for_records=False, include_inactive=False)
        db = get_db_session()
        agendamentos_criados = []

        for grupo_nome, crachas in grupos.items():
            if not crachas:
                continue
            clock_ids = clock_groups.get(grupo_nome, [])
            if not clock_ids:
                continue

            novo_agendamento = AgendamentoComando(
                usuario=session.get('username', 'Admin'),
                data_hora_execucao=dt_exec,
                comandos=json.dumps(comandos_dict),
                matriculas=json.dumps(crachas),
                relogios=json.dumps(clock_ids),
                observacao=observacao,
                status='Pendente'
            )
            db.add(novo_agendamento)
            db.commit()
            agendamentos_criados.append(novo_agendamento.id)
            log_action(f"Criou agendamento #{novo_agendamento.id} de comandos para local {grupo_nome}")

        db.close()

        if not agendamentos_criados:
            return jsonify({'sucesso': False, 'mensagem': 'Nenhum agendamento registrado (locais desativados, sem relógios ou sem crachás válidos).'}), 400

        return jsonify({'sucesso': True, 'mensagem': f'Agendamentos registrados com sucesso para todos os {len(agendamentos_criados)} locais.'})
    except Exception as e:
        return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar agendamentos: {str(e)}'}), 500

@app.route('/api/export', methods=['POST'])
@login_required
def export_excel():
    data = request.json
    records = data.get('records')
    
    if not records:
        return jsonify({'error': 'Sem dados para exportar'}), 400
        
    df = pd.DataFrame(records)
    
    # Check if records are for Interstício based on columns
    is_intersticio = "Secao" in df.columns or "NomeFuncao" in df.columns or "Gerencia" in df.columns
    if is_intersticio:
        columns_order = ["Matricula", "Nome", "NomeFuncao", "Secao", "Gerencia", "Local", "DataFormatada", "HoraFormatada"]
        download_filename = 'relatorio_intersticio.xlsx'
    else:
        columns_order = ["Matricula", "Nome", "Local", "Horario", "RelogioID", "NumeroSerieRep", "DataFormatada", "HoraFormatada"]
        download_filename = 'relatorio_ponto.xlsx'
        
    existing_cols = [col for col in columns_order if col in df.columns]
    df = df[existing_cols]
    
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Relatorio')
        
    output.seek(0)
    
    log_action('Exportou relatório para Excel')
    
    return send_file(
        output,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=download_filename
    )

@app.route('/api/export-pdf', methods=['POST'])
@login_required
def export_pdf():
    try:
        data = request.json
        records = data.get('records')
        
        if not records:
            return jsonify({'error': 'Sem dados para exportar'}), 400

        is_intersticio = any('Secao' in r or 'NomeFuncao' in r or 'Gerencia' in r for r in records)

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer, 
            pagesize=landscape(letter),
            leftMargin=36,
            rightMargin=36,
            topMargin=36,
            bottomMargin=36
        )
        elements = []
        
        # Styles
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        styles = getSampleStyleSheet()
        
        # Custom styles for cell wrapping
        cell_style = ParagraphStyle(
            'TableCellStyle',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=7.5,
            leading=9,
            alignment=1  # Center
        )

        header_cell_style = ParagraphStyle(
            'TableHeaderCellStyle',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8,
            leading=10,
            textColor=colors.whitesmoke,
            alignment=1  # Center
        )

        # Title
        title_text = "Relatório de Apuração de Interstício" if is_intersticio else "Relatório de Ponto"
        title = Paragraph(title_text, styles['Title'])
        elements.append(title)
        elements.append(Spacer(1, 12))

        # Table Data
        if is_intersticio:
            columns_definition = [
                ('Matricula', 'Matrícula', 55.0),
                ('Nome', 'Nome', 110.0),
                ('NomeFuncao', 'Cargo / Função', 110.0),
                ('Secao', 'Seção', 120.0),
                ('Gerencia', 'Gerência', 110.0),
                ('Local', 'Local Registro', 85.0),
                ('DataFormatada', 'Data Saída', 65.0),
                ('HoraFormatada', 'Hora Saída', 65.0)
            ]
            download_filename = 'relatorio_intersticio.pdf'
        else:
            columns_definition = [
                ('Matricula', 'Matrícula', 55.0),
                ('Nome', 'Nome', 130.0),
                ('Local', 'Local', 95.0),
                ('Horario', 'Horário', 110.0),
                ('RelogioID', 'Relógio', 45.0),
                ('NumeroSerieRep', 'N. Série', 105.0),
                ('DataFormatada', 'Data', 60.0),
                ('HoraFormatada', 'Hora', 60.0)
            ]
            download_filename = 'relatorio_ponto.pdf'

        # Determinar quais colunas estão ativas nos registros enviados
        active_cols = []
        if records:
            active_col_keys = set()
            for r in records:
                if isinstance(r, dict):
                    active_col_keys.update(r.keys())
            active_cols = [col for col in columns_definition if col[0] in active_col_keys]

        if not active_cols:
            active_cols = columns_definition

        headers = [col[1] for col in active_cols]
        header_row = [Paragraph(h, header_cell_style) for h in headers]
        table_data = [header_row]

        for r in records:
            row = []
            for col in active_cols:
                row.append(Paragraph(str(r.get(col[0]) or ''), cell_style))
            table_data.append(row)

        total_width_defined = sum(col[2] for col in active_cols)
        available_width = 720.0
        col_widths = [(col[2] / total_width_defined) * available_width for col in active_cols]

        # Create Table
        t = Table(table_data, colWidths=col_widths)
        
        # Style
        style = TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
            ('TOPPADDING', (0, 0), (-1, 0), 8),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ('TOPPADDING', (0, 1), (-1, -1), 6),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.beige]),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.lightgrey),
        ])
        t.setStyle(style)
        
        elements.append(t)
        doc.build(elements)
        
        buffer.seek(0)
        
        log_action('Exportou relatório para PDF')
        
        return send_file(
            buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=download_filename
        )

    except Exception as e:
        print(f"Erro ao gerar PDF: {e}")
        return jsonify({'error': 'Erro ao gerar PDF'}), 500

# ==========================================
# --- MODULE: CADASTROS (REGISTRATIONS) ----
# ==========================================

@app.route('/cadastros/pessoas')
@login_required
@permission_required('cadastros')
def cadastros_pessoas():
    log_action('Acessou menu de Cadastros - Pessoas')
    search = request.args.get('search', '').strip()
    ferias_inicio = request.args.get('ferias_inicio', '').strip()
    ferias_fim = request.args.get('ferias_fim', '').strip()
    demissao_inicio = request.args.get('demissao_inicio', '').strip()
    demissao_fim = request.args.get('demissao_fim', '').strip()
    secao_codigo = request.args.get('secao', '').strip()
    horario_codigo = request.args.get('horario', '').strip()
    gerencia_id = request.args.get('gerencia', '', type=int)
    situacao_id = request.args.get('situacao', '', type=int)
    page = request.args.get('page', 1, type=int)
    per_page = 20
    
    db = get_db_session()
    last_import_pessoas = None
    last_import_ferias = None
    try:
        setting_p = db.query(Setting).filter_by(key='last_import_pessoas_datetime').first()
        if setting_p:
            last_import_pessoas = setting_p.value
        setting_f = db.query(Setting).filter_by(key='last_import_ferias_datetime').first()
        if setting_f:
            last_import_ferias = setting_f.value

        query = db.query(Pessoa)
        if search:
            query = query.filter((Pessoa.chapa.like(f"%{search}%")) | (Pessoa.nome.like(f"%{search}%")))

        dt_ferias_inicio = None
        dt_ferias_fim = None

        if ferias_inicio:
            try:
                dt_ferias_inicio = datetime.datetime.strptime(ferias_inicio, "%Y-%m-%d")
            except ValueError:
                pass

        if ferias_fim:
            try:
                dt_ferias_fim = datetime.datetime.strptime(ferias_fim, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError:
                pass

        if dt_ferias_inicio:
            dt_ini_start = dt_ferias_inicio.replace(hour=0, minute=0, second=0)
            dt_ini_end = dt_ferias_inicio.replace(hour=23, minute=59, second=59)
            query = query.filter(
                Pessoa.data_inicio_ferias != None,
                Pessoa.data_inicio_ferias >= dt_ini_start,
                Pessoa.data_inicio_ferias <= dt_ini_end
            )

        if dt_ferias_fim:
            dt_fim_start = dt_ferias_fim.replace(hour=0, minute=0, second=0)
            dt_fim_end = dt_ferias_fim.replace(hour=23, minute=59, second=59)
            query = query.filter(
                Pessoa.data_fim_ferias != None,
                Pessoa.data_fim_ferias >= dt_fim_start,
                Pessoa.data_fim_ferias <= dt_fim_end
            )

        dt_demissao_inicio = None
        dt_demissao_fim = None

        if demissao_inicio:
            try:
                dt_demissao_inicio = datetime.datetime.strptime(demissao_inicio, "%Y-%m-%d")
            except ValueError:
                pass

        if demissao_fim:
            try:
                dt_demissao_fim = datetime.datetime.strptime(demissao_fim, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError:
                pass

        # Filtros adicionais
        if secao_codigo:
            query = query.filter(Pessoa.secao_codigo == secao_codigo)
        if horario_codigo:
            query = query.filter(Pessoa.horario_codigo == horario_codigo)
        if gerencia_id:
            query = query.filter(Pessoa.secao_codigo.in_(
                db.query(GerenciaSecao.secao_codigo).filter(GerenciaSecao.gerencia_id == gerencia_id)
            ))
        if situacao_id:
            query = query.filter(Pessoa.situacao_id == situacao_id)
            
            # Se for Demitido, aplica o filtro de período
            sit_obj = db.query(Situacao).filter_by(id=situacao_id).first()
            if sit_obj and sit_obj.descricao == 'Demitido':
                if dt_demissao_inicio:
                    query = query.filter(Pessoa.data_demissao >= dt_demissao_inicio)
                if dt_demissao_fim:
                    query = query.filter(Pessoa.data_demissao <= dt_demissao_fim)
        
        total = query.count()
        total_pages = (total + per_page - 1) // per_page
        if page < 1: page = 1
        if total_pages > 0 and page > total_pages: page = total_pages
        
        pessoas_list = query.order_by(Pessoa.nome).offset((page - 1) * per_page).limit(per_page).all()
        
        # Load dimension names
        # To avoid N+1 queries, load mappings
        secoes_map = {s.codigo: s.descricao for s in db.query(Secao).all()}
        horarios_map = {h.codigo: h.descricao for h in db.query(Horario).all()}
        situacoes_map = {sit.id: sit.descricao for sit in db.query(Situacao).all()}
        
        gerencias = {g.id: g.nome for g in db.query(Gerencia).all()}
        links = db.query(GerenciaSecao).all()
        gerencias_secao_map = {}
        for link in links:
            g_nome = gerencias.get(link.gerencia_id)
            if g_nome:
                if link.secao_codigo not in gerencias_secao_map:
                    gerencias_secao_map[link.secao_codigo] = []
                if g_nome not in gerencias_secao_map[link.secao_codigo]:
                    gerencias_secao_map[link.secao_codigo].append(g_nome)
        
        pessoas_data = []
        for p in pessoas_list:
            gerente_str = ', '.join(gerencias_secao_map.get(p.secao_codigo, [])) if p.secao_codigo in gerencias_secao_map else ''
            pessoas_data.append({
                'chapa': p.chapa,
                'nome': p.nome,
                'nome_funcao': p.nome_funcao,
                'secao_codigo': p.secao_codigo,
                'secao_desc': secoes_map.get(p.secao_codigo, ''),
                'gerente': gerente_str,
                'horario_codigo': p.horario_codigo,
                'horario_desc': horarios_map.get(p.horario_codigo, ''),
                'situacao_desc': situacoes_map.get(p.situacao_id, ''),
                'data_inicio_ferias': p.data_inicio_ferias.strftime('%d/%m/%Y') if p.data_inicio_ferias else None,
                'data_fim_ferias': p.data_fim_ferias.strftime('%d/%m/%Y') if p.data_fim_ferias else None,
                'pis_pasep': p.pis_pasep or '',
                'cpf': p.cpf or '',
                'data_nascimento': p.data_nascimento.strftime('%d/%m/%Y') if p.data_nascimento else '',
                'data_admissao': p.data_admissao.strftime('%d/%m/%Y') if p.data_admissao else '',
                'data_demissao': p.data_demissao.strftime('%d/%m/%Y') if p.data_demissao else ''
            })

        # Listas para preencher os combos de filtros
        secoes = db.query(Secao).order_by(Secao.descricao).all()
        horarios = db.query(Horario).order_by(Horario.descricao).all()
        gerencias = db.query(Gerencia).order_by(Gerencia.nome).all()
        situacoes = db.query(Situacao).order_by(Situacao.descricao).all()
            
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_pessoas.html',
            pessoas=pessoas_data,
            page=page,
            total_pages=total_pages,
            search=search,
            ferias_inicio=ferias_inicio,
            ferias_fim=ferias_fim,
            secao_codigo=secao_codigo,
            horario_codigo=horario_codigo,
            gerencia_id=gerencia_id,
            situacao_id=situacao_id,
            demissao_inicio=demissao_inicio,
            demissao_fim=demissao_fim,
            secoes=secoes,
            horarios=horarios,
            gerencias=gerencias,
            situacoes=situacoes,
            permissions=permissions,
            is_admin=session.get('is_admin'),
            last_import_pessoas=last_import_pessoas,
            last_import_ferias=last_import_ferias
        )
    finally:
        db.close()

@app.route('/api/cadastros/pessoas/exportar')
@login_required
@permission_required('cadastros')
def api_cadastros_pessoas_exportar():
    format_type = request.args.get('format', 'excel')
    search = request.args.get('search', '').strip()
    ferias_inicio = request.args.get('ferias_inicio', '').strip()
    ferias_fim = request.args.get('ferias_fim', '').strip()
    demissao_inicio = request.args.get('demissao_inicio', '').strip()
    demissao_fim = request.args.get('demissao_fim', '').strip()
    secao_codigo = request.args.get('secao', '').strip()
    horario_codigo = request.args.get('horario', '').strip()
    gerencia_id = request.args.get('gerencia', '', type=int)
    situacao_id = request.args.get('situacao', '', type=int)

    db = get_db_session()
    try:
        query = db.query(Pessoa)
        if search:
            query = query.filter((Pessoa.chapa.like(f"%{search}%")) | (Pessoa.nome.like(f"%{search}%")))

        dt_ferias_inicio = None
        dt_ferias_fim = None

        if ferias_inicio:
            try:
                dt_ferias_inicio = datetime.datetime.strptime(ferias_inicio, "%Y-%m-%d")
            except ValueError:
                pass

        if ferias_fim:
            try:
                dt_ferias_fim = datetime.datetime.strptime(ferias_fim, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError:
                pass

        if dt_ferias_inicio:
            dt_ini_start = dt_ferias_inicio.replace(hour=0, minute=0, second=0)
            dt_ini_end = dt_ferias_inicio.replace(hour=23, minute=59, second=59)
            query = query.filter(
                Pessoa.data_inicio_ferias != None,
                Pessoa.data_inicio_ferias >= dt_ini_start,
                Pessoa.data_inicio_ferias <= dt_ini_end
            )

        if dt_ferias_fim:
            dt_fim_start = dt_ferias_fim.replace(hour=0, minute=0, second=0)
            dt_fim_end = dt_ferias_fim.replace(hour=23, minute=59, second=59)
            query = query.filter(
                Pessoa.data_fim_ferias != None,
                Pessoa.data_fim_ferias >= dt_fim_start,
                Pessoa.data_fim_ferias <= dt_fim_end
            )

        dt_demissao_inicio = None
        dt_demissao_fim = None

        if demissao_inicio:
            try:
                dt_demissao_inicio = datetime.datetime.strptime(demissao_inicio, "%Y-%m-%d")
            except ValueError:
                pass

        if demissao_fim:
            try:
                dt_demissao_fim = datetime.datetime.strptime(demissao_fim, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
            except ValueError:
                pass

        if secao_codigo:
            query = query.filter(Pessoa.secao_codigo == secao_codigo)
        if horario_codigo:
            query = query.filter(Pessoa.horario_codigo == horario_codigo)
        if gerencia_id:
            query = query.filter(Pessoa.secao_codigo.in_(
                db.query(GerenciaSecao.secao_codigo).filter(GerenciaSecao.gerencia_id == gerencia_id)
            ))
        if situacao_id:
            query = query.filter(Pessoa.situacao_id == situacao_id)
            
            # Se for Demitido, aplica o filtro de período
            sit_obj = db.query(Situacao).filter_by(id=situacao_id).first()
            if sit_obj and sit_obj.descricao == 'Demitido':
                if dt_demissao_inicio:
                    query = query.filter(Pessoa.data_demissao >= dt_demissao_inicio)
                if dt_demissao_fim:
                    query = query.filter(Pessoa.data_demissao <= dt_demissao_fim)

        pessoas_list = query.order_by(Pessoa.nome).all()

        secoes_map = {s.codigo: s.descricao for s in db.query(Secao).all()}
        horarios_map = {h.codigo: h.descricao for h in db.query(Horario).all()}
        situacoes_map = {sit.id: sit.descricao for sit in db.query(Situacao).all()}

        gerencias = {g.id: g.nome for g in db.query(Gerencia).all()}
        links = db.query(GerenciaSecao).all()
        gerencias_secao_map = {}
        for link in links:
            g_nome = gerencias.get(link.gerencia_id)
            if g_nome:
                if link.secao_codigo not in gerencias_secao_map:
                    gerencias_secao_map[link.secao_codigo] = []
                if g_nome not in gerencias_secao_map[link.secao_codigo]:
                    gerencias_secao_map[link.secao_codigo].append(g_nome)

        colunas_param = request.args.get('colunas', '').strip()
        if colunas_param:
            cols_list = [c.strip() for c in colunas_param.split(',') if c.strip()]
        else:
            cols_list = ['chapa', 'nome', 'funcao', 'secao', 'gerente', 'situacao']

        colunas_map = {
            'chapa': ('Chapa', lambda p: p.chapa),
            'nome': ('Nome', lambda p: p.nome),
            'funcao': ('Função', lambda p: p.nome_funcao or 'Não informada'),
            'secao': ('Seção', lambda p: secoes_map.get(p.secao_codigo, 'Não associada')),
            'gerente': ('Gerente', lambda p: ', '.join(gerencias_secao_map.get(p.secao_codigo, [])) if gerencias_secao_map.get(p.secao_codigo) else 'Sem gerente definido'),
            'horario': ('Horário', lambda p: horarios_map.get(p.horario_codigo, 'Não associado')),
            'situacao': ('Situação', lambda p: situacoes_map.get(p.situacao_id, 'Não informada')),
            'pis': ('PIS/PASEP', lambda p: p.pis_pasep or '-'),
            'cpf': ('CPF', lambda p: p.cpf or '-'),
            'nascimento': ('Data Nascimento', lambda p: p.data_nascimento.strftime('%d/%m/%Y') if p.data_nascimento else '-'),
            'admissao': ('Data Admissão', lambda p: p.data_admissao.strftime('%d/%m/%Y') if p.data_admissao else '-'),
            'demissao': ('Data Demissão', lambda p: p.data_demissao.strftime('%d/%m/%Y') if p.data_demissao else '-'),
            'ferias_ini': ('Início Férias', lambda p: p.data_inicio_ferias.strftime('%d/%m/%Y') if p.data_inicio_ferias else '-'),
            'ferias_fim': ('Fim Férias', lambda p: p.data_fim_ferias.strftime('%d/%m/%Y') if p.data_fim_ferias else '-')
        }

        # Filter active columns
        cols_list = [c for c in cols_list if c in colunas_map]
        if not cols_list:
            cols_list = ['chapa', 'nome', 'funcao', 'secao', 'gerente', 'situacao']

        records = []
        for p in pessoas_list:
            rec = {}
            for col in cols_list:
                header, func = colunas_map[col]
                rec[header] = func(p)
            records.append(rec)

        if format_type == 'excel':
            df = pd.DataFrame(records)
            output = io.BytesIO()
            with pd.ExcelWriter(output, engine='openpyxl') as writer:
                df.to_excel(writer, index=False, sheet_name='Pessoas')
            output.seek(0)
            log_action('Exportou relatório de pessoas para Excel')
            return send_file(
                output,
                mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                as_attachment=True,
                download_name='relatorio_pessoas.xlsx'
            )
        else:
            buffer = io.BytesIO()
            doc = SimpleDocTemplate(
                buffer,
                pagesize=landscape(letter),
                leftMargin=36,
                rightMargin=36,
                topMargin=36,
                bottomMargin=36
            )
            elements = []
            
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            styles = getSampleStyleSheet()
            
            title_style = ParagraphStyle(
                'TitleStyle',
                parent=styles['Heading1'],
                fontName='Helvetica-Bold',
                fontSize=14,
                leading=16,
                textColor=colors.HexColor('#3269D9'),
                alignment=1,
                spaceAfter=15
            )
            
            cell_style = ParagraphStyle(
                'TableCellStyle',
                parent=styles['Normal'],
                fontName='Helvetica',
                fontSize=7,
                leading=8.5,
                alignment=1
            )

            header_cell_style = ParagraphStyle(
                'TableHeaderCellStyle',
                parent=styles['Normal'],
                fontName='Helvetica-Bold',
                fontSize=7.5,
                leading=9,
                textColor=colors.whitesmoke,
                alignment=1
            )
            
            elements.append(Paragraph("Relatório de Cadastro de Pessoas", title_style))
            
            headers = [colunas_map[col][0] for col in cols_list]
            table_data = [[Paragraph(h, header_cell_style) for h in headers]]
            
            for r in records:
                row_cells = []
                for h in headers:
                    row_cells.append(Paragraph(str(r.get(h, '-')), cell_style))
                table_data.append(row_cells)
                
            colunas_pesos = {
                'chapa': 60,
                'nome': 130,
                'funcao': 100,
                'secao': 120,
                'gerente': 110,
                'horario': 120,
                'situacao': 70,
                'pis': 70,
                'cpf': 70,
                'nascimento': 70,
                'admissao': 70,
                'demissao': 70,
                'ferias_ini': 70,
                'ferias_fim': 70
            }
            
            total_peso = sum(colunas_pesos.get(col, 70) for col in cols_list)
            col_widths = [(colunas_pesos.get(col, 70) / total_peso) * 720 for col in cols_list]
            
            t = Table(table_data, colWidths=col_widths, repeatRows=1)
            t.setStyle(TableStyle([
                ('BACKGROUND', (0,0), (-1,0), colors.HexColor('#141926')),
                ('ALIGN', (0,0), (-1,-1), 'CENTER'),
                ('VALIGN', (0,0), (-1,-1), 'MIDDLE'),
                ('GRID', (0,0), (-1,-1), 0.5, colors.grey),
                ('ROWBACKGROUNDS', (0,1), (-1,-1), [colors.white, colors.HexColor('#F9FAFB')]),
                ('TOPPADDING', (0,0), (-1,-1), 4),
                ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ]))
            elements.append(t)
            
            doc.build(elements)
            buffer.seek(0)
            log_action('Exportou relatório de pessoas para PDF')
            return send_file(
                buffer,
                mimetype='application/pdf',
                as_attachment=True,
                download_name='relatorio_pessoas.pdf'
            )
    finally:
        db.close()

@app.route('/cadastros/pessoas/<chapa>')
@login_required
@permission_required('cadastros')
def cadastros_pessoa_detalhe(chapa):
    log_action(f'Acessou detalhes da Pessoa: {chapa}')
    db = get_db_session()
    try:
        p = db.query(Pessoa).filter_by(chapa=chapa).first()
        if not p:
            flash('Funcionário não encontrado.', 'danger')
            return redirect(url_for('cadastros_pessoas'))
            
        secao = db.query(Secao).filter_by(codigo=p.secao_codigo).first()
        horario = db.query(Horario).filter_by(codigo=p.horario_codigo).first()
        situacao = db.query(Situacao).filter_by(id=p.situacao_id).first()
        
        gerente_nome = None
        if p.secao_codigo:
            links = db.query(GerenciaSecao).filter_by(secao_codigo=p.secao_codigo).all()
            if links:
                mgrs = [db.query(Gerencia).get(l.gerencia_id) for l in links]
                nomes = [m.nome for m in mgrs if m]
                if nomes:
                    gerente_nome = ', '.join(nomes)

        permissions = get_menu_permissions()
        return render_template(
            'cadastros_pessoa_detalhe.html',
            pessoa=p,
            secao=secao,
            gerente=gerente_nome,
            horario=horario,
            situacao=situacao,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/pessoas/<chapa>/limpar_ferias', methods=['POST'])
@login_required
@permission_required('cadastros')
def cadastros_pessoa_limpar_ferias(chapa):
    db = get_db_session()
    try:
        p = db.query(Pessoa).filter_by(chapa=chapa).first()
        if not p:
            flash('Funcionário não encontrado.', 'danger')
            return redirect(url_for('cadastros_pessoas'))

        p.data_inicio_ferias = None
        p.data_fim_ferias = None
        db.commit()
        log_action(f'Cancelou/limpou manualmente as férias da Pessoa: {p.chapa} ({p.nome})')
        flash(f'Férias de {p.nome} ({p.chapa}) canceladas/limpas com sucesso.', 'success')
    except Exception as e:
        db.rollback()
        flash(f'Erro ao limpar férias: {str(e)}', 'danger')
    finally:
        db.close()

    next_url = request.form.get('next', '').strip()
    if next_url and next_url.startswith('/') and not next_url.startswith('//'):
        return redirect(next_url)
    return redirect(url_for('cadastros_pessoas'))

@app.route('/cadastros/pessoas/<chapa>/ferias', methods=['POST'])
@login_required
@permission_required('cadastros')
def cadastros_pessoa_salvar_ferias(chapa):
    payload = request.get_json(silent=True) if request.is_json else None
    raw_ini = (payload.get('data_inicio_ferias') if payload else request.form.get('data_inicio_ferias'))
    raw_fim = (payload.get('data_fim_ferias') if payload else request.form.get('data_fim_ferias'))
    raw_ini = str(raw_ini).strip() if raw_ini is not None else ''
    raw_fim = str(raw_fim).strip() if raw_fim is not None else ''

    next_url = (request.form.get('next') or '').strip() if not request.is_json else ''
    def _safe_redirect():
        if next_url and next_url.startswith('/') and not next_url.startswith('//'):
            return redirect(next_url)
        return redirect(url_for('cadastros_pessoa_detalhe', chapa=chapa))

    if not raw_ini or not raw_fim:
        msg = 'Informe a Data Início e a Data Fim das férias.'
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': msg}), 400
        flash(msg, 'danger')
        return _safe_redirect()

    try:
        dt_ini = datetime.datetime.strptime(raw_ini, '%Y-%m-%d')
        dt_fim = datetime.datetime.strptime(raw_fim, '%Y-%m-%d')
        if not (1900 <= dt_ini.year <= 2100 and 1900 <= dt_fim.year <= 2100):
            raise ValueError('Ano fora do intervalo permitido')
    except ValueError:
        msg = 'Formato de data inválido. Utilize datas válidas (DD/MM/AAAA).'
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': msg}), 400
        flash(msg, 'danger')
        return _safe_redirect()

    if dt_ini > dt_fim:
        msg = 'A Data Início das Férias não pode ser maior que a Data Fim das Férias.'
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': msg}), 400
        flash(msg, 'danger')
        return _safe_redirect()

    db = get_db_session()
    try:
        p = db.query(Pessoa).filter_by(chapa=chapa).first()
        if not p:
            if request.is_json:
                return jsonify({'sucesso': False, 'mensagem': 'Funcionário não encontrado.'}), 404
            flash('Funcionário não encontrado.', 'danger')
            return redirect(url_for('cadastros_pessoas'))

        ja_possuia = bool(p.data_inicio_ferias or p.data_fim_ferias)
        p.data_inicio_ferias = dt_ini
        p.data_fim_ferias = dt_fim
        db.commit()

        periodo_br = f"{dt_ini.strftime('%d/%m/%Y')} a {dt_fim.strftime('%d/%m/%Y')}"
        acao_verbo = 'Alterou' if ja_possuia else 'Inseriu'
        log_action(f'{acao_verbo} manualmente as férias da Pessoa: {p.chapa} ({p.nome}) - {periodo_br}')

        if request.is_json:
            return jsonify({
                'sucesso': True,
                'chapa': p.chapa,
                'nome': p.nome,
                'data_inicio_ferias': dt_ini.strftime('%Y-%m-%d'),
                'data_fim_ferias': dt_fim.strftime('%Y-%m-%d')
            })

        flash(f'Férias de {p.nome} ({p.chapa}) salvas com sucesso ({periodo_br}).', 'success')
    except Exception as e:
        db.rollback()
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': f'Erro ao salvar férias: {str(e)}'}), 500
        flash(f'Erro ao salvar férias: {str(e)}', 'danger')
    finally:
        db.close()

    return _safe_redirect()

@app.route('/api/cadastros/pessoas/buscar', methods=['GET'])
@login_required
@permission_required('cadastros')
def api_cadastros_pessoas_buscar():
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify({'pessoas': []})

    db = get_db_session()
    try:
        pessoas = (
            db.query(Pessoa)
            .filter((Pessoa.chapa.like(f"%{q}%")) | (Pessoa.nome.like(f"%{q}%")))
            .order_by(Pessoa.nome)
            .limit(15)
            .all()
        )
        resultado = []
        for p in pessoas:
            resultado.append({
                'chapa': p.chapa,
                'nome': p.nome,
                'data_inicio_ferias': p.data_inicio_ferias.strftime('%Y-%m-%d') if p.data_inicio_ferias else '',
                'data_fim_ferias': p.data_fim_ferias.strftime('%Y-%m-%d') if p.data_fim_ferias else '',
                'data_inicio_ferias_br': p.data_inicio_ferias.strftime('%d/%m/%Y') if p.data_inicio_ferias else '',
                'data_fim_ferias_br': p.data_fim_ferias.strftime('%d/%m/%Y') if p.data_fim_ferias else '',
            })
        return jsonify({'pessoas': resultado})
    finally:
        db.close()

def map_excel_columns(df):
    import unicodedata
    import re

    def normalize(text):
        if not isinstance(text, str):
            text = str(text)
        text = unicodedata.normalize('NFKD', text).encode('ASCII', 'ignore').decode('ASCII')
        text = re.sub(r'[^a-zA-Z0-9]', '', text.lower())
        return text

    df_cols = list(df.columns)
    normalized_cols = [normalize(c) for c in df_cols]

    # Define candidates for header matching
    candidates = {
        'chapa': ['chapa', 'codigo', 'codigofuncionario'],
        'nome': ['nome', 'nomefuncionario', 'nomecompleto'],
        'nome_funcao': ['nomefuncao', 'funcao', 'cargo', 'nomecargo', 'descricaofuncao'],
        'desc_secao': ['descricaosecao', 'descsecao', 'secaodescricao'],
        'data_adm': ['datadeadmissao', 'dataadmissao', 'admissao', 'dtadmissao'],
        'data_dem': ['datadedemissao', 'datademissao', 'demissao', 'dtdemissao'],
        'desc_horario': ['descricaodohorario', 'descricaohorario', 'deschorario', 'horariodescricao'],
        'pis': ['nropispasep', 'pispasep', 'pis', 'pasep', 'numeropis'],
        'horario': ['horario', 'codigohorario', 'codhorario'],
        'secao': ['secao', 'codigosecao', 'codsecao'],
        'cpf': ['cpf', 'nrocpf', 'numerocpf'],
        'data_nasc': ['datadenascimento', 'datanascimento', 'nascimento', 'dtnascimento', 'dtnasc'],
        'situacao': ['descricaodasituacao', 'descricaosituacao', 'situacao', 'descsituacao']
    }

    mapping = {}
    matched_count = 0
    for key, patterns in candidates.items():
        found_idx = None
        for pattern in patterns:
            if pattern in normalized_cols:
                found_idx = normalized_cols.index(pattern)
                matched_count += 1
                break
        mapping[key] = found_idx

    # If we matched very few columns by name, assume headerless or completely different headers,
    # and fall back to positional mapping.
    if matched_count < 4:
        num_cols = len(df_cols)
        if num_cols >= 13:
            mapping = {
                'chapa': 0,
                'nome': 1,
                'nome_funcao': 2,
                'desc_secao': 3,
                'data_adm': 4,
                'data_dem': 5,
                'desc_horario': 6,
                'pis': 7,
                'horario': 8,
                'secao': 9,
                'cpf': 10,
                'data_nasc': 11,
                'situacao': 12
            }
        elif num_cols == 12:
            # Data de nascimento is missing (position 11), everything shifts left
            mapping = {
                'chapa': 0,
                'nome': 1,
                'nome_funcao': 2,
                'desc_secao': 3,
                'data_adm': 4,
                'data_dem': 5,
                'desc_horario': 6,
                'pis': 7,
                'horario': 8,
                'secao': 9,
                'cpf': 10,
                'data_nasc': None,
                'situacao': 11
            }
        else:
            mapping = {k: None for k in candidates.keys()}

    return mapping

@app.route('/cadastros/importar', methods=['GET', 'POST'])
@login_required
@permission_required('cadastros')
def cadastros_importar():
    import uuid
    
    # Handle GET request: clean up any dangling temp files
    if request.method == 'GET':
        temp_file = session.get('temp_import_file')
        if temp_file:
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except Exception:
                    pass
            session.pop('temp_import_file', None)

    if request.method == 'POST':
        # Check if this is a confirmation submit
        is_confirm = request.form.get('confirmar') == 'true'
        is_cancel = request.form.get('cancelar') == 'true'

        if is_cancel:
            temp_file = session.get('temp_import_file')
            if temp_file:
                if os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except Exception:
                        pass
                session.pop('temp_import_file', None)
            flash('Importação cancelada pelo usuário.', 'info')
            return redirect(url_for('cadastros_pessoas'))

        df = None
        
        if is_confirm:
            temp_filepath = session.get('temp_import_file')
            if not temp_filepath or not os.path.exists(temp_filepath):
                flash('Arquivo temporário não encontrado. Por favor, envie o arquivo novamente.', 'danger')
                session.pop('temp_import_file', None)
                return redirect(request.url)
            try:
                df = pd.read_excel(temp_filepath, engine='openpyxl')
            except Exception as e:
                flash(f'Erro ao ler o arquivo temporário: {e}', 'danger')
                try:
                    os.remove(temp_filepath)
                except Exception:
                    pass
                session.pop('temp_import_file', None)
                return redirect(request.url)
        else:
            if 'file' not in request.files:
                flash('Nenhum arquivo enviado.', 'danger')
                return redirect(request.url)
                
            file = request.files['file']
            if file.filename == '':
                flash('Nenhum arquivo selecionado.', 'danger')
                return redirect(request.url)
                
            if not (file.filename.endswith('.xls') or file.filename.endswith('.xlsx') or file.filename.endswith('.XLS') or file.filename.endswith('.XLSX')):
                flash('Tipo de arquivo inválido. Apenas .xls ou .xlsx são permitidos.', 'danger')
                return redirect(request.url)
                
            try:
                engine_to_use = 'xlrd' if (file.filename.endswith('.xls') or file.filename.endswith('.XLS')) else 'openpyxl'
                file_bytes = io.BytesIO(file.read())
                df = pd.read_excel(file_bytes, engine=engine_to_use)
            except Exception as e:
                flash(f'Erro ao processar o arquivo Excel: {e}', 'danger')
                return redirect(request.url)

        # Process the dataframe
        try:
            mapping = map_excel_columns(df)
            
            # Check mandatory columns
            mandatory_columns_names = {
                'chapa': 'Chapa',
                'nome': 'Nome',
                'nome_funcao': 'Nome Função',
                'desc_secao': 'Descrição Seção',
                'data_adm': 'Data de Admissão',
                'data_dem': 'Data de Demissão',
                'desc_horario': 'Descrição do Horário',
                'pis': 'Nro. PIS/PASEP',
                'horario': 'Horário',
                'secao': 'Seção',
                'cpf': 'CPF',
                'situacao': 'Descrição da Situação'
            }
            
            missing_mandatory = [name for key, name in mandatory_columns_names.items() if mapping[key] is None]
            if missing_mandatory:
                # Clean up temp file if present
                temp_filepath = session.get('temp_import_file')
                if temp_filepath and os.path.exists(temp_filepath):
                    try:
                        os.remove(temp_filepath)
                    except Exception:
                        pass
                session.pop('temp_import_file', None)
                flash(f'O arquivo enviado possui colunas obrigatórias ausentes: {", ".join(missing_mandatory)}.', 'danger')
                return redirect(url_for('cadastros_importar'))

            # Check if birth date column is missing and we haven't confirmed yet
            if mapping['data_nasc'] is None and not is_confirm:
                # Save df to temp file
                temp_filename = f"temp_import_{uuid.uuid4().hex}.xlsx"
                temp_filepath = os.path.join(os.getcwd(), temp_filename)
                df.to_excel(temp_filepath, index=False)
                session['temp_import_file'] = temp_filepath
                
                permissions = get_menu_permissions()
                return render_template(
                    'cadastros_importar.html',
                    permissions=permissions,
                    is_admin=session.get('is_admin'),
                    show_confirm=True,
                    missing_field='Data de Nascimento'
                )

            # Proceed to import
            db = get_db_session()
            
            # Cache dimensions for speed
            secoes = {s.codigo: s.codigo for s in db.query(Secao).all()}
            horarios = {h.codigo: h.codigo for h in db.query(Horario).all()}
            situacoes = {sit.descricao.strip().lower(): sit.id for sit in db.query(Situacao).all()}
            
            created_count = 0
            updated_count = 0
            
            def clean_numeric_str(val):
                if pd.isna(val):
                    return None
                s = str(val).strip()
                if s.endswith('.0'):
                    s = s[:-2]
                if s.lower() == 'nan':
                    return None
                return s
                
            def parse_dt(val):
                if pd.isna(val):
                    return None
                if isinstance(val, (datetime.datetime, datetime.date)):
                    return val
                try:
                    return pd.to_datetime(val).to_pydatetime()
                except Exception:
                    return None
                    
            for _, row in df.iterrows():
                chapa = clean_numeric_str(row.iloc[mapping['chapa']]) if mapping['chapa'] is not None else None
                if not chapa:
                    continue
                    
                nome = str(row.iloc[mapping['nome']]).strip() if mapping['nome'] is not None else ""
                nome_funcao = str(row.iloc[mapping['nome_funcao']]).strip() if (mapping['nome_funcao'] is not None and not pd.isna(row.iloc[mapping['nome_funcao']])) else None
                data_adm = parse_dt(row.iloc[mapping['data_adm']]) if mapping['data_adm'] is not None else None
                data_dem = parse_dt(row.iloc[mapping['data_dem']]) if mapping['data_dem'] is not None else None
                pis = clean_numeric_str(row.iloc[mapping['pis']]) if mapping['pis'] is not None else None
                horario_cod = clean_numeric_str(row.iloc[mapping['horario']]) if mapping['horario'] is not None else None
                secao_cod = clean_numeric_str(row.iloc[mapping['secao']]) if mapping['secao'] is not None else None
                cpf = clean_numeric_str(row.iloc[mapping['cpf']]) if mapping['cpf'] is not None else None
                
                if mapping['data_nasc'] is not None:
                    data_nasc = parse_dt(row.iloc[mapping['data_nasc']])
                else:
                    data_nasc = None
                    
                sit_desc = str(row.iloc[mapping['situacao']]).strip() if (mapping['situacao'] is not None and not pd.isna(row.iloc[mapping['situacao']])) else ''
                
                # Check mapping lookups
                h_cod = horarios.get(horario_cod)
                s_cod = secoes.get(secao_cod)
                sit_id = situacoes.get(sit_desc.lower())
                
                # Find if Pessoa exists
                p = db.query(Pessoa).filter_by(chapa=chapa).first()
                if p:
                    p.nome = nome
                    p.nome_funcao = nome_funcao
                    p.data_admissao = data_adm
                    p.data_demissao = data_dem
                    p.pis_pasep = pis
                    p.cpf = cpf
                    p.data_nascimento = data_nasc
                    p.horario_codigo = h_cod
                    p.secao_codigo = s_cod
                    p.situacao_id = sit_id
                    updated_count += 1
                else:
                    new_p = Pessoa(
                        chapa=chapa,
                        nome=nome,
                        nome_funcao=nome_funcao,
                        data_admissao=data_adm,
                        data_demissao=data_dem,
                        pis_pasep=pis,
                        cpf=cpf,
                        data_nascimento=data_nasc,
                        horario_codigo=h_cod,
                        secao_codigo=s_cod,
                        situacao_id=sit_id
                    )
                    db.add(new_p)
                    created_count += 1
            
            db.commit()
            
            # Salva data/hora da última importação de efetivo
            import_dt_str = get_local_now().strftime('%d/%m/%Y %H:%M')
            setting_p = db.query(Setting).filter_by(key='last_import_pessoas_datetime').first()
            if setting_p:
                setting_p.value = import_dt_str
            else:
                db.add(Setting(key='last_import_pessoas_datetime', value=import_dt_str))
            db.commit()

            log_action(f'Importou planilha de efetivo. Adicionados: {created_count}, Atualizados: {updated_count}')
            
            msg = f'Importação concluída com sucesso! {created_count} cadastros novos criados e {updated_count} cadastros atualizados.'
            if mapping['data_nasc'] is None:
                msg += ' (Nota: coluna Data de Nascimento ausente - cadastros ficaram com este campo vazio)'
            
            flash(msg, 'success')
            db.close()
            
            # Clean up temp file if we used one
            if is_confirm:
                temp_filepath = session.get('temp_import_file')
                if temp_filepath and os.path.exists(temp_filepath):
                    try:
                        os.remove(temp_filepath)
                    except Exception:
                        pass
                session.pop('temp_import_file', None)
                
            return redirect(url_for('cadastros_pessoas'))
            
        except Exception as e:
            if is_confirm:
                temp_filepath = session.get('temp_import_file')
                if temp_filepath and os.path.exists(temp_filepath):
                    try:
                        os.remove(temp_filepath)
                    except Exception:
                        pass
                session.pop('temp_import_file', None)
            flash(f'Erro ao processar o arquivo Excel: {e}', 'danger')
            return redirect(url_for('cadastros_importar'))

    permissions = get_menu_permissions()
    return render_template(
        'cadastros_importar.html',
        permissions=permissions,
        is_admin=session.get('is_admin')
    )

def map_excel_ferias_columns(df):
    import unicodedata
    import re

    def normalize(text):
        if not isinstance(text, str):
            text = str(text)
        text = unicodedata.normalize('NFKD', text).encode('ASCII', 'ignore').decode('ASCII')
        text = re.sub(r'[^a-zA-Z0-9]', '', text.lower())
        return text

    df_cols = list(df.columns)
    normalized_cols = [normalize(c) for c in df_cols]

    candidates = {
        'chapa': ['chapa', 'codigo', 'codigofuncionario', 'matricula'],
        'data_inicio': ['datainicio', 'datainicioferias', 'inicioferias', 'datadeinicio', 'inicio'],
        'data_fim': ['datafim', 'datafimferias', 'fimferias', 'datadefim', 'fim']
    }

    mapping = {}
    for key, patterns in candidates.items():
        found_idx = None
        for pattern in patterns:
            if pattern in normalized_cols:
                found_idx = normalized_cols.index(pattern)
                break
        mapping[key] = found_idx

    return mapping

@app.route('/cadastros/importar_ferias', methods=['GET', 'POST'])
@login_required
@permission_required('cadastros')
def cadastros_importar_ferias():
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('Nenhum arquivo enviado.', 'danger')
            return redirect(request.url)
            
        file = request.files['file']
        if file.filename == '':
            flash('Nenhum arquivo selecionado.', 'danger')
            return redirect(request.url)
            
        if not (file.filename.lower().endswith('.xls') or file.filename.lower().endswith('.xlsx')):
            flash('Tipo de arquivo inválido. Apenas .xls ou .xlsx são permitidos.', 'danger')
            return redirect(request.url)
            
        try:
            engine_to_use = 'xlrd' if file.filename.lower().endswith('.xls') else 'openpyxl'
            file_bytes = io.BytesIO(file.read())
            df = pd.read_excel(file_bytes, engine=engine_to_use)
        except Exception as e:
            flash(f'Erro ao processar o arquivo Excel: {e}', 'danger')
            return redirect(request.url)

        try:
            mapping = map_excel_ferias_columns(df)
            
            mandatory_columns = {
                'chapa': 'CHAPA',
                'data_inicio': 'DATA INICIO',
                'data_fim': 'DATA FIM'
            }
            
            missing = [name for key, name in mandatory_columns.items() if mapping[key] is None]
            if missing:
                flash(f'O arquivo enviado possui colunas obrigatórias ausentes: {", ".join(missing)}.', 'danger')
                return redirect(url_for('cadastros_importar_ferias'))

            db = get_db_session()
            updated_count = 0
            skipped_count = 0

            def clean_numeric_str(val):
                if pd.isna(val):
                    return None
                s = str(val).strip()
                if s.endswith('.0'):
                    s = s[:-2]
                if s.lower() == 'nan':
                    return None
                return s

            def parse_dt(val, col_name, row_idx, chapa_val):
                if pd.isna(val) or val is None or str(val).strip() == '':
                    return None
                dt_obj = None
                if isinstance(val, (datetime.datetime, datetime.date)):
                    dt_obj = val
                else:
                    try:
                        dt_obj = pd.to_datetime(val).to_pydatetime()
                    except Exception:
                        raise ValueError(f"Formato de data inválido '{val}' na coluna {col_name} (linha {row_idx + 2}, chapa {chapa_val}).")
                
                if dt_obj:
                    if dt_obj.year < 1900 or dt_obj.year > 2100:
                        raise ValueError(f"Data com ano fora do intervalo '{val}' na coluna {col_name} (linha {row_idx + 2}, chapa {chapa_val}). Verifique se o ano possui 4 dígitos (ex: 2026).")
                return dt_obj

            for idx, row in df.iterrows():
                chapa = clean_numeric_str(row.iloc[mapping['chapa']]) if mapping['chapa'] is not None else None
                if not chapa:
                    continue

                data_ini = parse_dt(row.iloc[mapping['data_inicio']], 'DATA INÍCIO', idx, chapa) if mapping['data_inicio'] is not None else None
                data_fim = parse_dt(row.iloc[mapping['data_fim']], 'DATA FIM', idx, chapa) if mapping['data_fim'] is not None else None

                p = db.query(Pessoa).filter_by(chapa=chapa).first()
                if p:
                    p.data_inicio_ferias = data_ini
                    p.data_fim_ferias = data_fim
                    updated_count += 1
                else:
                    skipped_count += 1

            db.commit()
            
            # Salva data/hora da última importação de férias
            import_dt_str = get_local_now().strftime('%d/%m/%Y %H:%M')
            setting_f = db.query(Setting).filter_by(key='last_import_ferias_datetime').first()
            if setting_f:
                setting_f.value = import_dt_str
            else:
                db.add(Setting(key='last_import_ferias_datetime', value=import_dt_str))
            db.commit()

            log_action(f'Importou planilha de férias. Atualizados: {updated_count}, Não encontrados: {skipped_count}')
            flash(f'Importação de férias concluída com sucesso! {updated_count} colaboradores tiveram suas férias atualizadas.', 'success')
            db.close()
            return redirect(url_for('cadastros_pessoas'))

        except Exception as e:
            flash(f'Erro ao processar a planilha de férias: {e}', 'danger')
            return redirect(url_for('cadastros_importar_ferias'))

    permissions = get_menu_permissions()
    return render_template(
        'cadastros_importar_ferias.html',
        permissions=permissions,
        is_admin=session.get('is_admin')
    )

@app.route('/cadastros/horarios')
@login_required
@permission_required('cadastros')
def cadastros_horarios():
    log_action('Acessou menu de Cadastros - Horários')
    search = request.args.get('search', '').strip()
    db = get_db_session()
    try:
        query = db.query(Horario)
        if search:
            query = query.filter((Horario.codigo.like(f"%{search}%")) | (Horario.descricao.like(f"%{search}%")))
        horarios = query.order_by(Horario.codigo).all()
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_horarios.html',
            horarios=horarios,
            search=search,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/horarios/<code>')
@login_required
@permission_required('cadastros')
def cadastros_horario_detalhe(code):
    log_action(f'Acessou detalhes do Horário: {code}')
    db = get_db_session()
    try:
        h = db.query(Horario).filter_by(codigo=code).first()
        if not h:
            flash('Horário não encontrado.', 'danger')
            return redirect(url_for('cadastros_horarios'))
        pessoas = db.query(Pessoa).filter_by(horario_codigo=code).order_by(Pessoa.nome).all()
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_horario_detalhe.html',
            horario=h,
            pessoas=pessoas,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/horarios/<code>/hora_virada', methods=['POST'])
@login_required
@permission_required('cadastros')
def cadastros_horario_atualizar_virada(code):
    payload = request.get_json(silent=True) if request.is_json else None
    raw_hora = (payload.get('hora_inicio_fim_dia') if payload else request.form.get('hora_inicio_fim_dia'))
    hora = str(raw_hora).strip() if raw_hora is not None and str(raw_hora).strip() else '00:00'

    try:
        parts = hora.split(':')
        if len(parts) != 2:
            raise ValueError('Formato inválido')
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError('Hora fora do intervalo')
        hora = f"{hh:02d}:{mm:02d}"
    except Exception:
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': 'Informe uma hora válida no formato HH:MM.'}), 400
        flash('Informe uma hora válida no formato HH:MM.', 'danger')
        next_url = request.form.get('next')
        return redirect(next_url or url_for('cadastros_horario_detalhe', code=code))

    db = get_db_session()
    try:
        h = db.query(Horario).filter_by(codigo=code).first()
        if not h:
            if request.is_json:
                return jsonify({'sucesso': False, 'mensagem': 'Horário não encontrado.'}), 404
            flash('Horário não encontrado.', 'danger')
            return redirect(url_for('cadastros_horarios'))

        h.hora_inicio_fim_dia = hora
        db.commit()
        log_action(f'Atualizou hora início/fim de dia do Horário {code} para {hora}')

        if request.is_json:
            return jsonify({'sucesso': True, 'codigo': h.codigo, 'hora_inicio_fim_dia': h.hora_inicio_fim_dia})

        flash(f'Hora início/fim de dia do horário {code} atualizada para {hora}.', 'success')
        next_url = request.form.get('next')
        return redirect(next_url or url_for('cadastros_horario_detalhe', code=code))
    except Exception as e:
        db.rollback()
        if request.is_json:
            return jsonify({'sucesso': False, 'mensagem': f'Erro ao atualizar horário: {str(e)}'}), 500
        flash(f'Erro ao atualizar horário: {str(e)}', 'danger')
        next_url = request.form.get('next')
        return redirect(next_url or url_for('cadastros_horario_detalhe', code=code))
    finally:
        db.close()

@app.route('/cadastros/secao')
@login_required
@permission_required('cadastros')
def cadastros_secao():
    log_action('Acessou menu de Cadastros - Seções')
    search = request.args.get('search', '').strip()
    db = get_db_session()
    try:
        query = db.query(Secao)
        if search:
            query = query.filter((Secao.codigo.like(f"%{search}%")) | (Secao.descricao.like(f"%{search}%")))
        secoes = query.order_by(Secao.codigo).all()
        
        gerencia_map = {}
        links = db.query(GerenciaSecao).all()
        for link in links:
            mgr = db.query(Gerencia).get(link.gerencia_id)
            if mgr:
                if link.secao_codigo not in gerencia_map:
                    gerencia_map[link.secao_codigo] = []
                gerencia_map[link.secao_codigo].append(mgr.nome)
                
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_secao.html',
            secoes=secoes,
            gerencia_map=gerencia_map,
            search=search,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/secao/<code>')
@login_required
@permission_required('cadastros')
def cadastros_secao_detalhe(code):
    log_action(f'Acessou detalhes da Seção: {code}')
    db = get_db_session()
    try:
        s = db.query(Secao).filter_by(codigo=code).first()
        if not s:
            flash('Seção não encontrada.', 'danger')
            return redirect(url_for('cadastros_secao'))
            
        links = db.query(GerenciaSecao).filter_by(secao_codigo=code).all()
        managers = []
        for l in links:
            mgr = db.query(Gerencia).get(l.gerencia_id)
            if mgr:
                managers.append(mgr)
                
        pessoas = db.query(Pessoa).filter_by(secao_codigo=code).order_by(Pessoa.nome).all()
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_secao_detalhe.html',
            secao=s,
            managers=managers,
            pessoas=pessoas,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/gerencia')
@login_required
@permission_required('cadastros')
def cadastros_gerencia():
    log_action('Acessou menu de Cadastros - Gerência')
    search = request.args.get('search', '').strip()
    db = get_db_session()
    try:
        query = db.query(Gerencia)
        if search:
            query = query.filter(Gerencia.nome.like(f"%{search}%"))
        gerencias = query.order_by(Gerencia.nome).all()
        
        secoes_map = {}
        for g in gerencias:
            links = db.query(GerenciaSecao).filter_by(gerencia_id=g.id).all()
            sec_list = []
            for l in links:
                sec = db.query(Secao).filter_by(codigo=l.secao_codigo).first()
                if sec:
                    sec_list.append(sec)
            secoes_map[g.id] = sec_list
            
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_gerencia.html',
            gerencias=gerencias,
            secoes_map=secoes_map,
            search=search,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/gerencia/<int:id>')
@login_required
@permission_required('cadastros')
def cadastros_gerencia_detalhe(id):
    log_action(f'Acessou detalhes da Gerência ID: {id}')
    db = get_db_session()
    try:
        g = db.query(Gerencia).get(id)
        if not g:
            flash('Gerente não encontrado.', 'danger')
            return redirect(url_for('cadastros_gerencia'))
            
        links = db.query(GerenciaSecao).filter_by(gerencia_id=id).all()
        secoes_codes = [l.secao_codigo for l in links]
        secoes = db.query(Secao).filter(Secao.codigo.in_(secoes_codes)).all() if secoes_codes else []
        pessoas = db.query(Pessoa).filter(Pessoa.secao_codigo.in_(secoes_codes)).order_by(Pessoa.nome).all() if secoes_codes else []
        
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_gerencia_detalhe.html',
            gerencia=g,
            secoes=secoes,
            pessoas=pessoas,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/situacao')
@login_required
@permission_required('cadastros')
def cadastros_situacao():
    log_action('Acessou menu de Cadastros - Situações')
    search = request.args.get('search', '').strip()
    db = get_db_session()
    try:
        query = db.query(Situacao)
        if search:
            query = query.filter(Situacao.descricao.like(f"%{search}%"))
        situacoes = query.order_by(Situacao.id).all()
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_situacao.html',
            situacoes=situacoes,
            search=search,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

@app.route('/cadastros/situacao/<int:id>')
@login_required
@permission_required('cadastros')
def cadastros_situacao_detalhe(id):
    log_action(f'Acessou detalhes da Situação ID: {id}')
    db = get_db_session()
    try:
        s = db.query(Situacao).get(id)
        if not s:
            flash('Situação não encontrada.', 'danger')
            return redirect(url_for('cadastros_situacao'))
            
        pessoas = db.query(Pessoa).filter_by(situacao_id=id).order_by(Pessoa.nome).all()
        permissions = get_menu_permissions()
        return render_template(
            'cadastros_situacao_detalhe.html',
            situacao=s,
            pessoas=pessoas,
            permissions=permissions,
            is_admin=session.get('is_admin')
        )
    finally:
        db.close()

if __name__ == '__main__':
    app.run(debug=True)
