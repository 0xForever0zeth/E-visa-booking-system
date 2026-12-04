"""
Dashboard de monitorização do Visa Bot — Flask + SocketIO (WebSocket).

CORRE NO MESMO PROCESSO do bot (numa thread daemon), lê diretamente as globais
_live_status e _sentinel da memória do processo. Zero latência, zero infra extra.

Não toca na lógica do bot — é uma camada de visualização read-only por cima do
estado que o bot já mantém. Se o dashboard falhar, o bot continua a correr.

Integração em api_bot.py (mínima, defensiva):
  - No topo:        import dashboard
  - No main():      dashboard.start_in_thread(DASHBOARD_TOKEN)
  - Em _update_live_status / _clear_live_status / _signal_*:
                    dashboard.emit_update()  (dentro de try/except)

Endpoints:
  GET  /?token=XXX          — página HTML (dark mode, tabela de contas)
  GET  /api/state?token=XXX — JSON completo (live_status + sentinel + métricas)
  WS   /socket.io           — push instantâneo quando o estado muda
"""
from __future__ import annotations

import os
import threading
import time
import logging
from collections import deque
from typing import Any, Dict, List, Optional

from flask import Flask, request, jsonify, render_template_string, Response
from flask_socketio import SocketIO

logger = logging.getLogger('VisaAPIv3').getChild('Dashboard')
# Carregar o HTML do dashboard a partir do arquivo externo
with open(os.path.join(os.path.dirname(__file__), 'dashboard.html'), 'r', encoding='utf-8') as f:
    _DASHBOARD_HTML = f.read()

# =================================================================================
# ESTADO LOCAL DO DASHBOARD — buffer de eventos + referências lazy às globais do bot
# =================================================================================
# O dashboard mantém o seu próprio buffer de eventos (timeline) porque as globais
# _live_status / _sentinel vivem no módulo api_bot e são lidas via lazy import.
# Isto evita dependência circular: api_bot importa dashboard, dashboard NÃO importa api_bot.

_event_buffer: deque = deque(maxlen=200)  # timeline dos últimos 200 eventos
_event_lock = threading.Lock()
_socketio: Optional[SocketIO] = None
_auth_token: Optional[str] = None
_start_time: float = time.time()

# Referências lazy às globais do bot (preenchidas por set_state_refs no arranque)
_live_status_ref: Dict = {}
_sentinel_ref: Dict = {}
_format_status_table_ref = None  # função format_status_table do api_bot

# =================================================================================
# QUESTHOLD STATE — tracking por conta (tempo em hold, nº keepalives, fase atual)
# =================================================================================
# Povoado pelo bot via update_quest_hold_state(). Lido por _build_snapshot() para
# alimentar a coluna "Hold/Phase" da tabela e o painel de progresso das 4 FASES.
_quest_hold_state: Dict[str, Dict] = {}  # account_id -> {started_at, keepalive_count, last_interaction, phase, phase_detail, phase_progress}
_quest_hold_lock = threading.Lock()

# =================================================================================
# BOOKING HISTORY — para exportação CSV
# =================================================================================
# Povoado pelo bot via record_booking(). Lido por /api/export/bookings.csv.
_booking_history: List[Dict] = []  # [{ts, username, date, period, pdf_path, posto_id}]
_booking_lock = threading.Lock()

# =================================================================================
# LOG BUFFER — para o terminal de logs ao vivo (push via WebSocket)
# =================================================================================
# Povoado por _DashboardLogHandler (anexado ao logger do bot). Lido por /api/logs.
_log_buffer: deque = deque(maxlen=500)  # últimos 500 logs
_log_lock = threading.Lock()


def set_state_refs(live_status: Dict, sentinel: Dict, format_fn=None):
    """O api_bot chama isto no arranque para partilhar as suas globais connosco.
    Sem isto, o dashboard não consegue ler o estado — mas não há import circular."""
    global _live_status_ref, _sentinel_ref, _format_status_table_ref
    _live_status_ref = live_status
    _sentinel_ref = sentinel
    _format_status_table_ref = format_fn


# =================================================================================
# QUESTHOLD STATE API — chamado pelo bot
# =================================================================================
def update_quest_hold_state(account_id: str, **kwargs):
    """Atualiza o estado de QuestHold para uma conta.
    Campos aceites: started_at, keepalive_count, last_interaction, phase (1-4),
    phase_detail, phase_progress (0-1), answered_count, total_to_answer.
    Se 'phase' = 0 ou None, limpa o estado (conta saiu do hold/fases).
    """
    if not account_id:
        return
    with _quest_hold_lock:
        if kwargs.get('phase') in (0, None) and 'phase' in kwargs and len(kwargs) == 1:
            _quest_hold_state.pop(account_id, None)
            return
        if account_id not in _quest_hold_state:
            _quest_hold_state[account_id] = {
                'started_at': time.time(),
                'keepalive_count': 0,
                'last_interaction': '',
                'phase': 0,
                'phase_detail': '',
                'phase_progress': 0.0,
                'answered_count': 0,
                'total_to_answer': 7,
            }
        _quest_hold_state[account_id].update(kwargs)
        _quest_hold_state[account_id]['updated_at'] = time.time()


def clear_quest_hold_state(account_id: str):
    """Limpa o estado de QuestHold para uma conta (booking done/failed)."""
    if account_id:
        with _quest_hold_lock:
            _quest_hold_state.pop(account_id, None)


# =================================================================================
# BOOKING HISTORY API — chamado pelo bot
# =================================================================================
def record_booking(username: str, date: str, period: str, pdf_path: str = '',
                   posto_id: str = '', account_id: str = ''):
    """Regista um agendamento confirmado para o histórico (export CSV)."""
    entry = {
        'ts': time.time(),
        'username': username or '?',
        'date': date or '',
        'period': period or '',
        'pdf_path': pdf_path or '',
        'posto_id': posto_id or '',
        'account_id': account_id or '',
    }
    with _booking_lock:
        _booking_history.append(entry)
    # Push via WebSocket para o frontend mostrar o flash verde
    try:
        emit_update('booking_confirmed',
                    f'{username} agendado: {date} {period}',
                    username, 'COMPLETED')
    except Exception:
        pass


def get_bookings() -> List[Dict]:
    with _booking_lock:
        return list(_booking_history)


# =================================================================================
# LOG HANDLER — captura logs do bot para o terminal ao vivo
# =================================================================================
class _DashboardLogHandler(logging.Handler):
    """Logging handler que captura logs para o buffer do dashboard.
    Anexado ao logger 'VisaAPIv3' pelo bot no arranque."""

    def __init__(self, level=logging.INFO):
        super().__init__(level)
        self.setFormatter(logging.Formatter(
            '%(asctime)s | %(levelname)-7s | %(message)s',
            datefmt='%H:%M:%S'
        ))

    def emit(self, record):
        try:
            msg = self.format(record)
            # Extrair username do [Worker-N][username] ou [QuestHold] username:
            username = ''
            try:
                import re
                m = re.search(r'\[Worker-\d+\]\[([^\]]+)\]', record.getMessage())
                if m:
                    username = m.group(1)
                else:
                    m = re.search(r'\[QuestHold\] ([^:]+):', record.getMessage())
                    if m:
                        username = m.group(1).strip()
            except Exception:
                pass
            entry = {
                'ts': time.time(),
                'level': record.levelname,
                'message': msg[:500],
                'username': username,
                'logger': record.name,
            }
            with _log_lock:
                _log_buffer.append(entry)
            # Push via WebSocket (throttled — só INFO+, máx 1 emit/s)
            if _socketio and record.levelno >= logging.INFO:
                try:
                    _socketio.emit('log_line', entry, namespace='/')
                except Exception:
                    pass
        except Exception:
            pass  # Nunca deixar o handler quebrar o bot


def attach_log_handler(logger_obj):
    """Anexa o _DashboardLogHandler ao logger do bot. Chamado pelo bot no arranque."""
    handler = _DashboardLogHandler()
    handler.setLevel(logging.INFO)
    logger_obj.addHandler(handler)
    return handler


def get_logs(limit: int = 200, username: str = '', level: str = '') -> List[Dict]:
    """Retorna os últimos N logs, opcionalmente filtrados por username/level."""
    with _log_lock:
        items = list(_log_buffer)
    if username:
        items = [l for l in items if not l.get('username') or l['username'] == username]
    if level:
        items = [l for l in items if l.get('level', '') == level.upper()]
    return items[-limit:]


# =================================================================================
# CONTROLO — pause/resume + forçar signal sentinela (thread-safe)
# =================================================================================
# O dashboard corre numa thread Flask; o bot corre no loop asyncio principal.
# Para comunicar entre threads usamos:
#   - _bot_paused: threading.Event (thread-safe por design) — lido pelo bot
#   - _bot_loop: referência ao asyncio loop do bot — para call_soon_threadsafe
# call_soon_threadsafe é a forma correta de agendar código no loop asyncio
# a partir de outra thread (chamar asyncio.Event.set() diretamente de outra
# thread não é seguro em CPython).

_bot_loop = None               # asyncio.AbstractEventLoop do bot
_bot_paused = threading.Event()  # set = pausado (não claim novas contas)


def set_event_loop(loop):
    """O api_bot chama isto no main() para partilhar o seu event loop connosco.
    Necessário para call_soon_threadsafe (forçar signal / re-eleição)."""
    global _bot_loop
    _bot_loop = loop


def is_paused() -> bool:
    """O bot chama isto no loop principal. True = não claim novas contas."""
    return _bot_paused.is_set()


def pause_bot():
    """Pausa o bot: não claim novas contas. As contas em curso continuam até terminar."""
    _bot_paused.set()
    _append_event('control', 'BOT PAUSED via dashboard — não vai claim novas contas (em curso continuam)', '', '')
    emit_update('control', 'BOT PAUSED via dashboard')


def resume_bot():
    """Resume o bot: volta a claim novas contas no próximo ciclo."""
    _bot_paused.clear()
    _append_event('control', 'BOT RESUMED via dashboard — a claim novas contas', '', '')
    emit_update('control', 'BOT RESUMED via dashboard')


def force_signal_slots():
    """Força o sinal 'slots found' da sentinela — todos os followers disparam /slots.
    Usa call_soon_threadsafe porque asyncio.Event.set() não é thread-safe.
    Cuidado: se NÃO houver vagas reais, cada follower gasta 1 captcha em vão."""
    if _bot_loop is None or not _sentinel_ref:
        return False, 'event loop ou sentinela não disponível'
    def _do():
        _sentinel_ref['found'] = True
        _sentinel_ref['slot_data'] = []  # followers vão fazer /slots e ver o que aparece
        _sentinel_ref['event'].set()
    _bot_loop.call_soon_threadsafe(_do)
    _append_event('control', 'FORCE SIGNAL disparado — todos os followers vão disparar /slots', '', '')
    emit_update('control', 'FORCE SIGNAL disparado via dashboard')
    return True, 'signal disparado'


def force_sentinel_reelection():
    """Força a morte da sentinela atual → followers fazem re-eleição.
    Útil se a sentinela estiver presa (sessão morta mas não detetada)."""
    if _bot_loop is None or not _sentinel_ref:
        return False, 'event loop ou sentinela não disponível'
    old_sentinel = _sentinel_ref.get('sentinel_id', '?')
    def _do():
        _sentinel_ref['found'] = False
        _sentinel_ref['sentinel_id'] = None
        _sentinel_ref['event'].set()
    _bot_loop.call_soon_threadsafe(_do)
    _append_event('control', f'FORCE RE-ELECTION — sentinela {old_sentinel} forçada a morte, followers vão re-eleger', '', '')
    emit_update('control', f'FORCE RE-ELECTION — sentinela {old_sentinel} morta')
    return True, f'sentinela {old_sentinel} morta, re-eleição em curso'


# =================================================================================
# BUFFER DE EVENTOS (timeline) — alimentado por emit_update()
# =================================================================================
def _append_event(event_type: str, detail: str, username: str = '', stage: str = ''):
    """Adiciona um evento ao buffer da timeline (chamado pelo bot via emit_update)."""
    evt = {
        'ts': time.time(),
        'type': event_type,
        'detail': (detail or '')[:200],
        'username': username,
        'stage': stage or '',
    }
    with _event_lock:
        _event_buffer.append(evt)


def get_events(limit: int = 50) -> List[Dict]:
    with _event_lock:
        items = list(_event_buffer)
    return items[-limit:]


# =================================================================================
# SNAPSHOT — lê as globais do bot e constrói o JSON para a UI
# =================================================================================
def _build_snapshot() -> Dict[str, Any]:
    """Constrói um snapshot completo do estado do bot para a UI/API/WebSocket."""
    now = time.time()
    accounts: List[Dict] = []
    for acc_id, info in _live_status_ref.items():
        accounts.append({
            'id': acc_id,
            'username': info.get('username', '?'),
            'stage': info.get('stage', '-'),
            'event': info.get('event', '-'),
            'detail': (info.get('detail') or '')[:120],
            'age_s': round(now - info.get('updated_at', now), 1),
        })
    # Ordenar por username para a tabela ser estável
    accounts.sort(key=lambda a: str(a.get('username') or '~'))

    # Contadores globais por stage
    stage_counts: Dict[str, int] = {}
    for a in accounts:
        s = a['stage']
        stage_counts[s] = stage_counts.get(s, 0) + 1

    # Estado da sentinela
    sentinel_state = {
        'sentinel_id': _sentinel_ref.get('sentinel_id'),
        'generation': _sentinel_ref.get('generation', 0),
        'found': _sentinel_ref.get('found', False),
        'has_slot_data': _sentinel_ref.get('slot_data') is not None,
    }

    # Identificar a conta que é sentinela (para highlight na tabela)
    sentinel_username = None
    if sentinel_state['sentinel_id']:
        for a in accounts:
            if a['id'] == sentinel_state['sentinel_id']:
                sentinel_username = a['username']
                break

    return {
        'ts': now,
        'uptime_s': round(now - _start_time, 1),
        'accounts': accounts,
        'accounts_total': len(accounts),
        'stage_counts': stage_counts,
        'sentinel': sentinel_state,
        'sentinel_username': sentinel_username,
        'events': get_events(30),
        'paused': _bot_paused.is_set(),
        'quest_hold': _build_quest_hold_snapshot(now),
        'bookings_count': len(get_bookings()),
        'dia_d': _build_dia_d_snapshot(),
    }


def _build_dia_d_snapshot() -> Dict:
    """Snapshot dos componentes dia_d (stealth, sniper, stress, captcha pool, NTP,
    e a telemetria DIA-D P10: site up/down, login rate, strike loop, browser
    militar, f25/RGPDAccepted).
    Defensive — se dia_d_kit não estiver disponível, retorna estado vazio."""
    try:
        import dia_d_kit
        return dia_d_kit.get_dia_d_snapshot()
    except Exception as e:
        return {
            'error': f'dia_d_kit não disponível: {type(e).__name__}: {e}',
            'stealth_mode': False,
            'sniper_armed': False,
            'stress': {'active': False, 'total_polls': 0, 'failures': 0, 'ratio': 0.0},
            'captcha_pool_size': 0,
            'captcha_pool_target': 0,
            'ntp_synced': False,
            'ntp_drift_ms': 0.0,
            'active_sentinels': [],
            'multi_sentinel_count': 1,
            'telegram_configured': False,
            # P10 — telemetria DIA-D (valores neutros quando o kit falta)
            'site': {'state': 'unknown', 'up_reports': 0, 'down_reports': 0,
                     'uptime_ratio': 0.0, 'state_age_s': -1},
            'login': {'total': 0, 'success': 0, 'failed': 0, 'window_s': 3600,
                      'window_total': 0, 'window_success': 0, 'rate_1h': None,
                      'last_age_s': -1},
            'strike_loop': {'active': False, 'attempts': 0, 'activations': 0,
                            'last_activation_age_s': -1, 'last_attempt_age_s': -1},
            'light_browser': {'sessions': 0, 'blocked': 0, 'allowed': 0,
                              'last_session_age_s': -1},
            'f25': {'checks': 0, 'reinjections': 0, 'last_result': 'unknown',
                    'last_detail': '', 'last_age_s': -1},
        }


def _build_quest_hold_snapshot(now: float) -> List[Dict]:
    """Constrói o snapshot do estado de QuestHold de cada conta.
    Para cada conta em hold ou numa das 4 fases, retorna:
      {account_id, username, started_at, hold_elapsed_s, keepalive_count,
       last_interaction, phase, phase_detail, phase_progress, answered_count,
       total_to_answer}
    """
    items: List[Dict] = []
    with _quest_hold_lock:
        for acc_id, st in _quest_hold_state.items():
            # Procurar username no live_status
            username = '?'
            live = _live_status_ref.get(acc_id)
            if live:
                username = live.get('username', '?')
            started = st.get('started_at', now)
            items.append({
                'account_id': acc_id,
                'username': username,
                'started_at': started,
                'hold_elapsed_s': round(now - started, 1),
                'keepalive_count': st.get('keepalive_count', 0),
                'last_interaction': st.get('last_interaction', '')[:60],
                'phase': st.get('phase', 0),
                'phase_detail': st.get('phase_detail', '')[:80],
                'phase_progress': st.get('phase_progress', 0.0),
                'answered_count': st.get('answered_count', 0),
                'total_to_answer': st.get('total_to_answer', 7),
            })
    items.sort(key=lambda x: x.get('username', '~'))
    return items


# =================================================================================
# EMIT — chamado pelo bot quando o estado muda (defensivo, nunca lança)
# =================================================================================
def emit_update(event_type: str = 'status', detail: str = '',
                username: str = '', stage: str = ''):
    """Chamado pelo bot (em _update_live_status / _clear_live_status / sinais sentinela)
    para (1) adicionar à timeline e (2) fazer push via WebSocket aos browsers conectados.

    É DEFENSIVO: se o SocketIO ainda não estiver pronto, ou se algo falhar, limita-se
    a logar em debug — nunca lança exceção para não quebrar o bot.
    """
    try:
        _append_event(event_type, detail, username, stage)
    except Exception:
        pass
    if _socketio is None:
        return
    try:
        _socketio.emit('state_update', _build_snapshot(), namespace='/')
    except Exception as exc:
        logger.debug(f"[Dashboard] emit falhou (non-fatal): {type(exc).__name__}: {exc}")


# =================================================================================
# FLASK APP
# =================================================================================
def _check_token() -> bool:
    """Verifica o token de auth. Vem de ?token=XXX na URL ou do header Authorization."""
    if not _auth_token:
        return True  # auth desativada
    # Query param
    tok = request.args.get('token', '')
    if tok and tok == _auth_token:
        return True
    # Header
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        if auth[7:] == _auth_token:
            return True
    # Cookie (para WebSocket reconectar sem reenviar token na query)
    tok = request.cookies.get('dash_token', '')
    if tok and tok == _auth_token:
        return True
    return False


def create_app(token: Optional[str]) -> Flask:
    """Cria a Flask app + SocketIO. Chamado por start_in_thread()."""
    global _auth_token, _socketio
    _auth_token = token

    app = Flask(__name__)
    app.config['SECRET_KEY'] = os.environ.get('DASHBOARD_SECRET', 'visa-bot-dash-default')
    socketio = SocketIO(app, async_mode='threading', cors_allowed_origins='*',
                        ping_timeout=60, ping_interval=25)
    _socketio = socketio

    # ---- Página HTML (dark mode, single-page) ----
    @app.route('/')
    def index():
        if not _check_token():
            return render_template_string(_LOGIN_HTML), 401
        resp = Response(render_template_string(_DASHBOARD_HTML))
        # Definir cookie para as próximas requisições
        tok = request.args.get('token', '')
        if tok:
            resp.set_cookie('dash_token', tok, max_age=86400*7, httponly=False, samesite='Lax')
        return resp

    # ---- API JSON ----
    @app.route('/api/state')
    def api_state():
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        return jsonify(_build_snapshot())

    @app.route('/api/events')
    def api_events():
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        limit = int(request.args.get('limit', '50'))
        return jsonify({'events': get_events(limit)})

    @app.route('/health')
    def health():
        # Health check sem auth (para monitoring externo)
        return jsonify({'ok': True, 'uptime_s': round(time.time() - _start_time, 1)})

    # ---- Logs ao vivo (para o terminal) ----
    @app.route('/api/logs')
    def api_logs():
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        limit = int(request.args.get('limit', '200'))
        username = request.args.get('username', '')
        level = request.args.get('level', '')
        return jsonify({'logs': get_logs(limit, username, level)})

    # ---- Export CSV de agendamentos ----
    @app.route('/api/export/bookings.csv')
    def api_export_bookings():
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        bookings = get_bookings()
        import csv as csv_mod
        import io as io_mod
        out = io_mod.StringIO()
        writer = csv_mod.writer(out)
        writer.writerow(['timestamp_utc', 'timestamp_local', 'username', 'date', 'period', 'posto_id', 'pdf_path', 'account_id'])
        for b in bookings:
            from datetime import datetime, timezone
            ts = b.get('ts', 0)
            dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec='seconds') if ts else ''
            dt_local = datetime.fromtimestamp(ts).isoformat(timespec='seconds') if ts else ''
            writer.writerow([dt_utc, dt_local, b.get('username', ''), b.get('date', ''),
                             b.get('period', ''), b.get('posto_id', ''),
                             b.get('pdf_path', ''), b.get('account_id', '')])
        csv_str = out.getvalue()
        return Response(
            csv_str,
            mimetype='text/csv',
            headers={'Content-Disposition': 'attachment; filename=bookings.csv'}
        )

    # ---- Stats resumidas (saldo de captchas, proxies, etc) ----
    @app.route('/api/stats')
    def api_stats():
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        return jsonify({
            'bookings_count': len(get_bookings()),
            'logs_buffer_size': len(_log_buffer),
            'events_buffer_size': len(_event_buffer),
            'quest_hold_active': len(_quest_hold_state),
            'uptime_s': round(time.time() - _start_time, 1),
        })

    # ---- Endpoints de CONTROLO (POST, com auth) ----
    @app.route('/api/control/<action>', methods=['POST'])
    def control(action):
        if not _check_token():
            return jsonify({'error': 'unauthorized'}), 401
        if action == 'pause':
            pause_bot()
            return jsonify({'ok': True, 'paused': True, 'msg': 'Bot pausado — não vai claim novas contas'})
        if action == 'resume':
            resume_bot()
            return jsonify({'ok': True, 'paused': False, 'msg': 'Bot resumido — a claim novas contas'})
        if action == 'force_signal':
            ok, msg = force_signal_slots()
            return jsonify({'ok': ok, 'msg': msg})
        if action == 'force_reelection':
            ok, msg = force_sentinel_reelection()
            return jsonify({'ok': ok, 'msg': msg})
        return jsonify({'error': f'unknown action: {action}'}), 400

    # ---- WebSocket connect ----
    @socketio.on('connect')
    def on_connect():
        # Validar token via query string do handshake do SocketIO
        tok = request.args.get('token', '')
        if _auth_token and tok != _auth_token:
            return False  # rejeita a conexão
        try:
            _socketio.emit('state_update', _build_snapshot(), to=request.sid)
        except Exception:
            pass

    return app


# =================================================================================
# ARRANQUE — chamado pelo api_bot no main()
# =================================================================================
_dash_thread: Optional[threading.Thread] = None


def start_in_thread(token: Optional[str] = None, host: str = '0.0.0.0',
                    port: int = 8080):
    """Arranca o Flask + SocketIO numa thread daemon. Non-blocking.

    O bot chama isto uma vez no main(). A thread corre para sempre em background.
    Se falhar, loga e continua — o bot não deve parar por causa do dashboard.
    """
    global _dash_thread
    if _dash_thread is not None and _dash_thread.is_alive():
        logger.warning("[Dashboard] já está a correr — ignorando start duplicado")
        return
    try:
        app = create_app(token)
        _dash_thread = threading.Thread(
            target=lambda: _socketio.run(app, host=host, port=port,
                                         allow_unsafe_werkzeug=True,
                                         log_output=False),
            name='Dashboard-Flask',
            daemon=True,
        )
        _dash_thread.start()
        logger.info(f"[Dashboard] arrancou em http://{host}:{port}/"
                    + (f"?token={token}" if token else ""))
    except Exception as exc:
        logger.error(f"[Dashboard] falha ao arrancar (non-fatal para o bot): "
                     f"{type(exc).__name__}: {exc}")


# =================================================================================
# HTML — dark mode (paleta do competidor), single-page, tabela de contas
# =================================================================================
_LOGIN_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Visa Bot Dashboard</title>
<style>
body{font-family:-apple-system,Segoe UI,sans-serif;background:#0d1117;color:#c9d1d9;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.box{background:#161b22;border:1px solid #30363d;padding:2rem;border-radius:8px;text-align:center}
input{background:#21262d;border:1px solid #30363d;color:#c9d1d9;padding:.6rem 1rem;
border-radius:6px;width:240px;font-size:14px}
button{background:#1f6feb;color:#fff;border:none;padding:.6rem 1.2rem;border-radius:6px;
cursor:pointer;margin-left:.5rem;font-size:14px}
button:hover{background:#388bfd}
</style></head><body><div class="box">
<h2>⚡ Visa Bot Dashboard</h2><p style="color:#8b949e">Token necessário</p>
<form onsubmit="location='/?token='+encodeURIComponent(this.t.value);return false">
<input name="t" placeholder="token" autofocus>
<button type="submit">Entrar</button></form></div></body></html>"""
