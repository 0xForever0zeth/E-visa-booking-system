"""
DIA D KIT — módulo de operações especiais para o dia de abertura de vagas.

Componentes:
  P1 — SENTINEL STEALTH MODE (jitter lognormal + UA rotation)
  P2 — CAPTCHA POOL (pré-mint para followers)
  P3 — NTP SYNC + CLOCK DRIFT MONITOR
  P4 — SNIPER MODE (polling 2s na última milha)
  P5 — BURST MODE (followers disparam /slots sem reload)
  P6 — STRESS MODE DETECTOR
  P7 — TELEGRAM ALERTS
  P8 — MULTI-SENTINEL FAILOVER
  P9 — BOOKING RACE PROTECTION
  P10 — TELEMETRIA DIA-D (site up/down, login rate, strike loop,
        browser militar, f25/RGPDAccepted)

Importado por api_bot.py. Não tem dependências circulares.
"""
from __future__ import annotations

import os
import time
import random
import math
import asyncio
import threading
import json
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("VisaAPIv3").getChild("DiaD")

# =================================================================================
# CONFIG — todas as variáveis lidas do ambiente com defaults sensatos
# =================================================================================

# P1 — STEALTH MODE
STEALTH_MODE = os.environ.get("STEALTH_MODE", "1").lower() not in ("0", "false", "no", "")
STEALTH_POLL_MIN = float(os.environ.get("STEALTH_POLL_MIN", "10"))
STEALTH_POLL_MAX = float(os.environ.get("STEALTH_POLL_MAX", "30"))
STEALTH_POLL_MU = float(os.environ.get("STEALTH_POLL_MU", "2.8"))  # lognormal mu
STEALTH_POLL_SIGMA = float(os.environ.get("STEALTH_POLL_SIGMA", "0.4"))  # lognormal sigma
STEALTH_UA_ROTATION = os.environ.get("STEALTH_UA_ROTATION", "1").lower() not in ("0", "false", "no", "")

# P2 — CAPTCHA POOL
CAPTCHA_POOL_SIZE = int(os.environ.get("CAPTCHA_POOL_SIZE", "5"))
CAPTCHA_POOL_REFILL_INTERVAL = float(os.environ.get("CAPTCHA_POOL_REFILL_INTERVAL", "30"))

# P3 — NTP SYNC
NTP_SYNC_ON_BOOT = os.environ.get("NTP_SYNC_ON_BOOT", "1").lower() not in ("0", "false", "no", "")
NTP_SERVER = os.environ.get("NTP_SERVER", "pool.ntp.org")

# P4 — SNIPER MODE
SNIPER_MODE = os.environ.get("SNIPER_MODE", "1").lower() not in ("0", "false", "no", "")
SNIPER_INTERVAL = float(os.environ.get("SNIPER_INTERVAL", "2"))
SNIPER_ARM_MINUTES_BEFORE = float(os.environ.get("SNIPER_ARM_MINUTES_BEFORE", "10"))
SNIPER_DISARM_MINUTES_AFTER = float(os.environ.get("SNIPER_DISARM_MINUTES_AFTER", "30"))

# P5 — BURST MODE
BURST_MODE = os.environ.get("BURST_MODE", "1").lower() not in ("0", "false", "no", "")

# P6 — STRESS DETECTOR
STRESS_WINDOW_S = float(os.environ.get("STRESS_WINDOW_S", "300"))
STRESS_THRESHOLD = float(os.environ.get("STRESS_THRESHOLD", "0.6"))

# P7 — TELEGRAM
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# P8 — MULTI-SENTINEL
MULTI_SENTINEL_COUNT = int(os.environ.get("MULTI_SENTINEL_COUNT", "1"))

# P9 — RACE PROTECTION
RACE_PROTECTION = os.environ.get("RACE_PROTECTION", "1").lower() not in ("0", "false", "no", "")


# =================================================================================
# P1 — SENTINEL STEALTH MODE
# =================================================================================
# Distribuição lognormal para pausas humanas (mostly quick, occasionally slow).
# Distribuição uniforme é uma assinatura de bot reconhecível.

STEALTH_USER_AGENTS = [
    # Chrome Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    # Firefox Windows
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0",
    # Chrome Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    # Safari Mac
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15",
]


def stealth_poll_interval(base_interval: float = 15.0) -> float:
    """Retorna um intervalo de polling com jitter lognormal (human-like).
    Se STEALTH_MODE estiver desativado, retorna o base_interval fixo.
    O resultado é clampado entre STEALTH_POLL_MIN e STEALTH_POLL_MAX.
    """
    if not STEALTH_MODE:
        return base_interval
    # Lognormal: mostly quick, occasionally slow (right-skewed)
    raw = random.lognormvariate(STEALTH_POLL_MU, STEALTH_POLL_SIGMA)
    # Clamp ao intervalo configurado
    result = max(STEALTH_POLL_MIN, min(STEALTH_POLL_MAX, raw))
    return result


def get_stealth_user_agent(seed: Optional[str] = None) -> str:
    """Retorna um User-Agent aleatório da pool. Se seed fornecido, é determinístico
    (mesma conta = mesmo UA, para manter consistência de fingerprint)."""
    if not STEALTH_UA_ROTATION:
        return STEALTH_USER_AGENTS[0]
    if seed:
        # Hash determinístico para mesma conta
        idx = hash(seed) % len(STEALTH_USER_AGENTS)
        return STEALTH_USER_AGENTS[idx]
    return random.choice(STEALTH_USER_AGENTS)


def human_delay_lognormal(min_s: float = 0.5, max_s: float = 2.0) -> float:
    """Delay humano com distribuição lognormal (em vez de uniform).
    Right-skewed: mostly quick, occasionally slow."""
    if not STEALTH_MODE:
        return random.uniform(min_s, max_s)
    mu = math.log((min_s + max_s) / 2)
    sigma = 0.3
    raw = random.lognormvariate(mu, sigma)
    return max(min_s, min(max_s * 2, raw))


# =================================================================================
# P2 — CAPTCHA POOL
# =================================================================================
# Thread-safe pool de captchas pré-resolvidos. Followers usam da pool no signal
# (0ms vs 3-5s para resolver na hora).

_captcha_pool: List[Dict] = []  # [{token, ts, account_id}]
_captcha_pool_lock = threading.Lock()
_captcha_pool_refiller_task: Optional[asyncio.Task] = None
_captcha_solver_fn = None  # injetado pelo bot no arranque


def set_captcha_solver_fn(fn):
    """O bot chama isto no arranque para partilhar a função de resolver captcha."""
    global _captcha_solver_fn
    _captcha_solver_fn = fn


async def get_captcha_from_pool(max_age_s: float = 95.0) -> Optional[str]:
    """Pega um captcha da pool (mais novo primeiro). Remove da pool.
    Retorna None se pool vazia ou todos expirados."""
    with _captcha_pool_lock:
        now = time.time()
        # Filtrar expirados
        fresh = [c for c in _captcha_pool if now - c["ts"] < max_age_s]
        _captcha_pool[:] = fresh
        if not fresh:
            return None
        # Pegar o mais novo (menor idade)
        fresh.sort(key=lambda c: c["ts"], reverse=True)
        token = fresh.pop(0)["token"]
        _captcha_pool[:] = fresh
    return token


def get_captcha_pool_size() -> int:
    """Retorna o tamanho atual da pool (para dashboard)."""
    with _captcha_pool_lock:
        now = time.time()
        return sum(1 for c in _captcha_pool if now - c["ts"] < 95.0)


def add_captcha_to_pool(token: str, account_id: str = "pool"):
    """Adiciona um captcha resolvido à pool."""
    if not token:
        return
    with _captcha_pool_lock:
        _captcha_pool.append({"token": token, "ts": time.time(), "account_id": account_id})
        # Manter só os mais recentes (limitar tamanho)
        if len(_captcha_pool) > CAPTCHA_POOL_SIZE * 2:
            _captcha_pool.sort(key=lambda c: c["ts"], reverse=True)
            _captcha_pool[:] = _captcha_pool[:CAPTCHA_POOL_SIZE * 2]


async def start_captcha_pool_refiller(captcha_solver_fn, target_size: int = None):
    """Thread que mantém a pool abastecida. Chamada pelo bot no arranque.
    captcha_solver_fn: async function (task_type, site_url, site_key) -> token
    """
    global _captcha_pool_refiller_task
    target = target_size or CAPTCHA_POOL_SIZE

    async def _refill_loop():
        logger.info(f"[CaptchaPool] Refiller iniciado — target={target} captchas")
        while True:
            try:
                current = get_captcha_pool_size()
                needed = target - current
                if needed > 0:
                    logger.info(f"[CaptchaPool] Pool tem {current}/{target} — mintando {needed} novos")
                    # Mintar em paralelo (até 3 simultâneos para não saturar CapSolver)
                    batch = min(needed, 3)
                    tasks = []
                    for i in range(batch):
                        try:
                            t = asyncio.create_task(captcha_solver_fn())
                            tasks.append(t)
                        except Exception as e:
                            logger.debug(f"[CaptchaPool] create_task falhou: {e}")
                    if tasks:
                        done, pending = await asyncio.wait(tasks, timeout=30, return_when=asyncio.ALL_COMPLETED)
                        for t in done:
                            try:
                                token = t.result()
                                if token:
                                    add_captcha_to_pool(token)
                            except Exception as e:
                                logger.debug(f"[CaptchaPool] mint falhou: {e}")
                await asyncio.sleep(CAPTCHA_POOL_REFILL_INTERVAL)
            except asyncio.CancelledError:
                logger.info("[CaptchaPool] Refiller cancelado")
                break
            except Exception as e:
                logger.warning(f"[CaptchaPool] Refiller erro: {type(e).__name__}: {e}")
                await asyncio.sleep(10)

    _captcha_pool_refiller_task = asyncio.create_task(_refill_loop())


# =================================================================================
# P3 — NTP SYNC + CLOCK DRIFT
# =================================================================================
_ntp_offset: float = 0.0  # segundos (server_time - local_time)
_ntp_synced: bool = False
_ntp_last_sync: float = 0.0


def sync_ntp(server: str = None) -> Tuple[bool, float, str]:
    """Sincroniza com servidor NTP. Retorna (success, offset_s, message).
    Não bloqueia — faz uma query única com timeout de 5s."""
    global _ntp_offset, _ntp_synced, _ntp_last_sync
    srv = server or NTP_SERVER
    try:
        import socket
        import struct
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(5)
        # NTP packet (LI=0, VN=3, Mode=3)
        packet = b"\x1b" + 47 * b"\x00"
        t0 = time.time()
        sock.sendto(packet, (srv, 123))
        data, _ = sock.recvfrom(1024)
        t1 = time.time()
        sock.close()
        # Parse NTP timestamp (bytes 40-47)
        secs = struct.unpack("!Q", data[40:48])[0] >> 32
        frac = struct.unpack("!Q", data[40:48])[0] & 0xFFFFFFFF
        ntp_time = secs - 2208988800 + frac / 4294967296  # NTP epoch → Unix epoch
        # Offset = servidor - local (com correção de round-trip)
        rtt = t1 - t0
        _ntp_offset = ntp_time - (t0 + rtt / 2)
        _ntp_synced = True
        _ntp_last_sync = time.time()
        msg = f"NTP sync OK: offset={_ntp_offset*1000:.1f}ms (server={srv})"
        logger.info(f"[NTP] {msg}")
        return True, _ntp_offset, msg
    except Exception as e:
        _ntp_synced = False
        msg = f"NTP sync FALHOU: {type(e).__name__}: {e}"
        logger.warning(f"[NTP] {msg}")
        return False, 0.0, msg


def get_clock_drift_ms() -> float:
    """Retorna o drift do relógio em ms (positivo = local está adiantado)."""
    return _ntp_offset * 1000 if _ntp_synced else 0.0


def is_ntp_synced() -> bool:
    return _ntp_synced


def get_ntp_last_sync_age() -> float:
    return time.time() - _ntp_last_sync if _ntp_last_sync else -1


# =================================================================================
# P4 — SNIPER MODE
# =================================================================================
# Quando now >= SLOT_OPEN_HOUR - SNIPER_ARM_MINUTES_BEFORE, sentinel muda para 2s
# Auto-desativa SNIPER_DISARM_MINUTES_AFTER após SLOT_OPEN_HOUR

_sniper_armed: bool = False
_sniper_armed_at: float = 0.0


def should_sniper_mode(slot_open_hour: int, slot_open_minute: int,
                       slot_open_tz: str = "Europe/Lisbon") -> bool:
    """Retorna True se estamos na janela de sniper mode.
    - Arma SNIPER_ARM_MINUTES_BEFORE antes da hora de abertura
    - Desarma SNIPER_DISARM_MINUTES_AFTER depois da abertura
    """
    global _sniper_armed, _sniper_armed_at
    if not SNIPER_MODE:
        return False
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(slot_open_tz)
        now_local = datetime.now(tz)
        target = now_local.replace(hour=slot_open_hour, minute=slot_open_minute, second=0, microsecond=0)
        # Se já passou a hora alvo (ex: abertura foi às 10h, agora são 11h), usar a próxima
        if now_local > target:
            from datetime import timedelta
            target = target + timedelta(days=1)
        delta_s = (target - now_local).total_seconds()
        # Armar 10 min antes, desarmar 30 min depois
        if delta_s <= SNIPER_ARM_MINUTES_BEFORE * 60 and delta_s >= -SNIPER_DISARM_MINUTES_AFTER * 60:
            if not _sniper_armed:
                _sniper_armed = True
                _sniper_armed_at = time.time()
                logger.info(f"[Sniper] ARMED — delta={delta_s:.0f}s até abertura, polling {SNIPER_INTERVAL}s")
            return True
        if _sniper_armed and delta_s < -SNIPER_DISARM_MINUTES_AFTER * 60:
            _sniper_armed = False
            logger.info(f"[Sniper] DISARMED — janela de {SNIPER_DISARM_MINUTES_AFTER}min após abertura expirou")
        return _sniper_armed
    except Exception as e:
        logger.debug(f"[Sniper] check falhou: {e}")
        return False


def get_sniper_interval() -> float:
    """Retorna o intervalo de sniper mode (2s default)."""
    return SNIPER_INTERVAL


def is_sniper_armed() -> bool:
    return _sniper_armed


def get_sniper_armed_age() -> float:
    return time.time() - _sniper_armed_at if _sniper_armed_at else -1


# =================================================================================
# P5 — BURST MODE
# =================================================================================
# Followers disparam /slots direto via fetch in-page (sem reload Schedule.jsp)
# Só ativo se BURST_MODE=1

def is_burst_mode() -> bool:
    return BURST_MODE


# =================================================================================
# P6 — STRESS MODE DETECTOR
# =================================================================================
# Rolling window de 5 min: se > 60% polls falharam → STRESS MODE

_stress_events: List[Dict] = []  # [{ts, success: bool}]
_stress_lock = threading.Lock()
_stress_mode_active: bool = False


def record_poll_result(success: bool):
    """Regista o resultado de um poll (sucesso ou falha) para análise de stress."""
    with _stress_lock:
        now = time.time()
        _stress_events.append({"ts": now, "success": success})
        # Remover eventos antigos (fora da janela)
        cutoff = now - STRESS_WINDOW_S
        _stress_events[:] = [e for e in _stress_events if e["ts"] >= cutoff]


def is_stress_mode() -> bool:
    """Retorna True se estamos em stress mode (> 60% falhas na última janela)."""
    global _stress_mode_active
    with _stress_lock:
        if len(_stress_events) < 5:
            _stress_mode_active = False
            return False
        failures = sum(1 for e in _stress_events if not e["success"])
        ratio = failures / len(_stress_events)
        was_active = _stress_mode_active
        _stress_mode_active = ratio >= STRESS_THRESHOLD
        if _stress_mode_active and not was_active:
            logger.warning(f"[Stress] STRESS MODE ATIVADO — {failures}/{len(_stress_events)} falhas ({ratio*100:.0f}%) na última janela de {STRESS_WINDOW_S:.0f}s")
        elif not _stress_mode_active and was_active:
            logger.info(f"[Stress] STRESS MODE DESATIVADO — servidor estável")
        return _stress_mode_active


def get_stress_stats() -> Dict:
    """Retorna stats para o dashboard."""
    with _stress_lock:
        total = len(_stress_events)
        if total == 0:
            return {"active": False, "total_polls": 0, "failures": 0, "ratio": 0.0}
        failures = sum(1 for e in _stress_events if not e["success"])
        return {
            "active": _stress_mode_active,
            "total_polls": total,
            "failures": failures,
            "ratio": failures / total,
        }


# =================================================================================
# P7 — TELEGRAM ALERTS
# =================================================================================

def send_telegram(message: str) -> bool:
    """Envia mensagem para o Telegram (se configurado). Non-blocking."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return False
    try:
        import urllib.request
        import urllib.parse
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        data = urllib.parse.urlencode({
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
        }).encode()
        req = urllib.request.Request(url, data=data, method="POST")
        # Thread separada para não bloquear
        threading.Thread(target=lambda: _send_telegram_sync(req), daemon=True).start()
        return True
    except Exception as e:
        logger.debug(f"[Telegram] send falhou: {e}")
        return False


def _send_telegram_sync(req):
    try:
        import urllib.request
        resp = urllib.request.urlopen(req, timeout=5)
        if resp.status != 200:
            logger.debug(f"[Telegram] HTTP {resp.status}")
    except Exception as e:
        logger.debug(f"[Telegram] sync send falhou: {e}")


def alert_slots_found(username: str, n_slots: int):
    """Alerta Telegram quando vagas são encontradas."""
    msg = f"🚨 <b>VAGAS ENCONTRADAS</b>\n\nConta: <code>{username}</code>\nVagas: <b>{n_slots}</b>\n\nFollowers vão disparar /slots agora!"
    send_telegram(msg)


def alert_booking_confirmed(username: str, date: str, period: str, pdf_path: str = ""):
    """Alerta Telegram quando booking é confirmado."""
    msg = f"✅ <b>AGENDAMENTO CONFIRMADO</b>\n\nConta: <code>{username}</code>\nData: <b>{date}</b>\nPeríodo: <b>{period}</b>"
    if pdf_path:
        msg += f"\nPDF: <code>{pdf_path}</code>"
    send_telegram(msg)


def alert_session_dead(username: str, reason: str = ""):
    """Alerta Telegram quando uma sessão morre."""
    msg = f"⚠️ <b>SESSÃO MORTA</b>\n\nConta: <code>{username}</code>\nMotivo: {reason or 'desconhecido'}"
    send_telegram(msg)


def alert_stress_mode(active: bool):
    """Alerta Telegram quando stress mode muda de estado."""
    if active:
        msg = f"🔴 <b>STRESS MODE ATIVADO</b>\n\nServidor em stress (30s↑/90s↓). Aumentar retries, baixar threshold."
    else:
        msg = f"🟢 <b>STRESS MODE DESATIVADO</b>\n\nServidor estável."
    send_telegram(msg)


def alert_sniper_armed():
    """Alerta Telegram quando sniper mode é armado."""
    msg = f"🎯 <b>SNIPER MODE ARMED</b>\n\nPolling a {SNIPER_INTERVAL}s. Pronto para detetar vagas em milissegundos."
    send_telegram(msg)


# =================================================================================
# P8 — MULTI-SENTINEL FAILOVER
# =================================================================================
# Em vez de 1 sentinel, ter N sentinels em paralelo. Primeiro que deteta → signal.

_active_sentinels: Dict[str, Dict] = {}  # account_id -> {started_at, last_poll, proxy}
_sentinels_lock = threading.Lock()


def register_sentinel(account_id: str, proxy: str = "") -> bool:
    """Regista um sentinel ativo. Retorna True se aceito."""
    with _sentinels_lock:
        if account_id in _active_sentinels:
            return True
        if len(_active_sentinels) >= MULTI_SENTINEL_COUNT:
            return False
        _active_sentinels[account_id] = {
            "started_at": time.time(),
            "last_poll": time.time(),
            "proxy": proxy,
        }
        return True


def unregister_sentinel(account_id: str):
    """Remove um sentinel (morreu ou encontrou vagas)."""
    with _sentinels_lock:
        _active_sentinels.pop(account_id, None)


def update_sentinel_poll(account_id: str):
    """Atualiza o last_poll de um sentinel."""
    with _sentinels_lock:
        if account_id in _active_sentinels:
            _active_sentinels[account_id]["last_poll"] = time.time()


def get_active_sentinels() -> List[Dict]:
    """Retorna lista de sentinels ativos (para dashboard)."""
    with _sentinels_lock:
        now = time.time()
        return [
            {
                "account_id": aid,
                "started_at": s["started_at"],
                "last_poll_age": now - s["last_poll"],
                "proxy": s.get("proxy", ""),
            }
            for aid, s in _active_sentinels.items()
        ]


# =================================================================================
# P9 — BOOKING RACE PROTECTION
# =================================================================================
# Lock por account_id antes do POST. Evita 2 followers da mesma conta dispararem.

_booking_locks: Dict[str, asyncio.Lock] = {}
_booking_locks_lock = threading.Lock()


def get_booking_lock(account_id: str) -> asyncio.Lock:
    """Retorna um lock async por account_id. Cria se não existir."""
    with _booking_locks_lock:
        if account_id not in _booking_locks:
            _booking_locks[account_id] = asyncio.Lock()
        return _booking_locks[account_id]


def is_race_protection_enabled() -> bool:
    return RACE_PROTECTION


# =================================================================================
# P10 — TELEMETRIA DIA-D (site up/down, login rate, strike loop, browser militar, f25)
# =================================================================================
# Estado "leve" (thread-safe, sem dependências) que o bot alimenta em runtime e o
# dashboard lê via get_dia_d_snapshot(). Tudo defensivo — nunca lança.

# --- P10.1: SITE UP/DOWN ---------------------------------------------------------
# O bot reporta 'up' quando o site responde (keepalive 200, poll de /slots OK) e
# 'down' quando não (redirect de sessão, erro de transporte). O dashboard mostra o
# estado atual + o ratio up/down (uptime aproximado medido pelas nossas sondas).
_site_lock = threading.Lock()
_site_state: str = "unknown"        # 'up' | 'down' | 'unknown'
_site_state_since: float = 0.0      # ts em que o estado atual começou
_site_up: int = 0
_site_down: int = 0


def set_site_cycle(state: str) -> None:
    """Regista o ciclo do site ('up'/'down'). Chamado pelo bot nos keepalives,
    nos polls de /slots e no strike loop. Nunca lança."""
    st = "up" if state == "up" else ("down" if state == "down" else None)
    if st is None:
        return
    global _site_state, _site_state_since, _site_up, _site_down
    try:
        with _site_lock:
            now = time.time()
            if st != _site_state:
                _site_state = st
                _site_state_since = now
            if st == "up":
                _site_up += 1
            else:
                _site_down += 1
    except Exception:
        pass


def get_site_stats() -> Dict:
    with _site_lock:
        total = _site_up + _site_down
        return {
            "state": _site_state,
            "up_reports": _site_up,
            "down_reports": _site_down,
            "uptime_ratio": round(_site_up / total, 3) if total else 0.0,
            "state_age_s": round(time.time() - _site_state_since, 1)
            if _site_state_since
            else -1,
        }


# --- P10.2: LOGIN RATE -----------------------------------------------------------
# Cada tentativa de login (sucesso/falha) vai para uma janela deslizante; o
# dashboard mostra a taxa de sucesso na última hora + totais.
_login_lock = threading.Lock()
_login_events: deque = deque(maxlen=1000)  # [(ts, success)]


def record_login_attempt(success: bool) -> None:
    try:
        with _login_lock:
            _login_events.append((time.time(), bool(success)))
    except Exception:
        pass


def get_login_stats(window_s: float = 3600.0) -> Dict:
    with _login_lock:
        now = time.time()
        total = len(_login_events)
        ok = sum(1 for _, s in _login_events if s)
        recent = [(ts, s) for ts, s in _login_events if now - ts <= window_s]
        recent_ok = sum(1 for _, s in recent if s)
        last_age = round(now - _login_events[-1][0], 1) if _login_events else -1
    rate = (recent_ok / len(recent)) if recent else None
    return {
        "total": total,
        "success": ok,
        "failed": total - ok,
        "window_s": int(window_s),
        "window_total": len(recent),
        "window_success": recent_ok,
        "rate_1h": round(rate, 3) if rate is not None else None,
        "last_age_s": last_age,
    }


# --- P10.3: STRIKE LOOP ----------------------------------------------------------
_strike_lock = threading.Lock()
_strike_active: bool = False
_strike_attempts: int = 0
_strike_activations: int = 0
_strike_last_activation: float = 0.0
_strike_last_attempt: float = 0.0


def set_strike_loop_active(active: bool) -> None:
    """Ativa/desativa o estado 'strike loop a correr' (1 ativação = 1 evento)."""
    global _strike_active, _strike_activations, _strike_last_activation
    try:
        with _strike_lock:
            if active and not _strike_active:
                _strike_activations += 1
                _strike_last_activation = time.time()
            _strike_active = bool(active)
    except Exception:
        pass


def inc_strike_loop_attempt() -> None:
    global _strike_attempts, _strike_last_attempt
    try:
        with _strike_lock:
            _strike_attempts += 1
            _strike_last_attempt = time.time()
    except Exception:
        pass


def get_strike_loop_stats() -> Dict:
    with _strike_lock:
        now = time.time()
        return {
            "active": _strike_active,
            "attempts": _strike_attempts,
            "activations": _strike_activations,
            "last_activation_age_s": round(now - _strike_last_activation, 1)
            if _strike_last_activation
            else -1,
            "last_attempt_age_s": round(now - _strike_last_attempt, 1)
            if _strike_last_attempt
            else -1,
        }


# --- P10.4: BROWSER MILITAR ------------------------------------------------------
_light_lock = threading.Lock()
_light_sessions: int = 0
_light_blocked: int = 0
_light_allowed: int = 0
_light_last_session: float = 0.0


def set_light_browser(blocked: int = 0, allowed: int = 0) -> None:
    """Regista 1 sessão de browser com o modo militar aplicado (route+CSS)."""
    global _light_sessions, _light_blocked, _light_allowed, _light_last_session
    try:
        with _light_lock:
            _light_sessions += 1
            _light_blocked += max(0, int(blocked or 0))
            _light_allowed += max(0, int(allowed or 0))
            _light_last_session = time.time()
    except Exception:
        pass


def track_light_browser_traffic(blocked: int = 0, allowed: int = 0) -> None:
    """Contabiliza tráfego bloqueado/permitido pelo route interception (por request)."""
    global _light_blocked, _light_allowed
    try:
        with _light_lock:
            if blocked:
                _light_blocked += int(blocked)
            if allowed:
                _light_allowed += int(allowed)
    except Exception:
        pass


def get_light_browser_stats() -> Dict:
    with _light_lock:
        return {
            "sessions": _light_sessions,
            "blocked": _light_blocked,
            "allowed": _light_allowed,
            "last_session_age_s": round(time.time() - _light_last_session, 1)
            if _light_last_session
            else -1,
        }


# --- P10.5: f25 / RGPDAccepted — verificação pós-preenchimento --------------------
_f25_lock = threading.Lock()
_f25_checks: int = 0
_f25_reinjections: int = 0
_f25_last_result: str = ""      # 'ok' | 're-injected' | 'error'
_f25_last_detail: str = ""
_f25_last_ts: float = 0.0


def set_f25_status(result: str, detail: str = "", reinjected: int = 0) -> None:
    """Regista o resultado da verificação pós-preenchimento dos campos críticos
    (f0sf1/f30/f31/f25/f14/RGPDAccepted). result: 'ok' | 're-injected' | 'error'."""
    global _f25_checks, _f25_reinjections, _f25_last_result, _f25_last_detail, _f25_last_ts
    try:
        with _f25_lock:
            _f25_checks += 1
            _f25_reinjections += max(0, int(reinjected or 0))
            _f25_last_result = str(result or "")
            _f25_last_detail = str(detail or "")[:120]
            _f25_last_ts = time.time()
    except Exception:
        pass


def get_f25_stats() -> Dict:
    with _f25_lock:
        return {
            "checks": _f25_checks,
            "reinjections": _f25_reinjections,
            "last_result": _f25_last_result or "unknown",
            "last_detail": _f25_last_detail,
            "last_age_s": round(time.time() - _f25_last_ts, 1) if _f25_last_ts else -1,
        }


# =================================================================================
# SNAPSHOT — para o dashboard
# =================================================================================
def get_dia_d_snapshot() -> Dict:
    """Retorna snapshot de todos os componentes dia_d para o dashboard."""
    return {
        "stealth_mode": STEALTH_MODE,
        "sniper_armed": is_sniper_armed(),
        "sniper_armed_age_s": get_sniper_armed_age(),
        "sniper_interval": SNIPER_INTERVAL,
        "stress": get_stress_stats(),
        "captcha_pool_size": get_captcha_pool_size(),
        "captcha_pool_target": CAPTCHA_POOL_SIZE,
        "ntp_synced": is_ntp_synced(),
        "ntp_drift_ms": get_clock_drift_ms(),
        "ntp_last_sync_age_s": get_ntp_last_sync_age(),
        "active_sentinels": get_active_sentinels(),
        "multi_sentinel_count": MULTI_SENTINEL_COUNT,
        "burst_mode": is_burst_mode(),
        "race_protection": is_race_protection_enabled(),
        "telegram_configured": bool(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID),
        # P10 — telemetria DIA-D (site up/down, login rate, strike loop,
        # browser militar, f25/RGPDAccepted)
        "site": get_site_stats(),
        "login": get_login_stats(),
        "strike_loop": get_strike_loop_stats(),
        "light_browser": get_light_browser_stats(),
        "f25": get_f25_stats(),
    }
