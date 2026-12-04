import httpx
from curl_cffi import requests as curl_requests
from curl_cffi.requests import exceptions as curl_exceptions
import time
import itertools
import shutil
import threading
import os
import sys
import json
import re
import math
import random
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode
from typing import Optional, Dict, List, Tuple, Any
from zoneinfo import ZoneInfo  # Python 3.9+ — handles Europe/Lisbon DST automatically

# patchright is a drop-in, undetected Playwright fork. The target site's custom
# BotDetectorLib fingerprints Playwright/Puppeteer/Selenium by name and uses toString
# anti-tampering, so vanilla Playwright (and playwright-stealth's JS overrides) are
# detected and never reach the login form. patchright hides the CDP/Playwright signature
# at a level the page JS can't see — PoC on 2026-11-24 passed the challenge and reached
# the real E-VISA login page. Same async API, so this is a drop-in import swap.
from patchright.async_api import async_playwright, Browser, Error as PlaywrightError

# FIX (compat): playwright-stealth >= 2.0 removeu stealth_async(); a API nova é
# Stealth().apply_stealth_async(context/page). Mantém os dois caminhos para funcionar
# tanto na 1.x (VPS pode ter a antiga) quanto na 2.x (pip fresco).
try:
    from playwright_stealth import stealth_async  # playwright-stealth 1.x
except ImportError:
    stealth_async = None
if stealth_async is None:
    try:
        from playwright_stealth import Stealth as _Stealth

        _stealth_inst = _Stealth()

        async def stealth_async(target):  # noqa: E302 — shim compatível com 1.x
            await _stealth_inst.apply_stealth_async(target)
    except ImportError:
        # sem playwright-stealth instalado: no-op assíncrono em vez de None, senão
        # `await stealth_async(context)` nos call sites rebenta com
        # TypeError: 'NoneType' object is not callable (confirmado em run live 2026-11-24).
        async def stealth_async(target):  # noqa: E302
            return None


# =================================================================================
# CONFIGURATION
# =================================================================================
WORKING_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_URL = "https://pedidodevistos.mne.gov.pt"
SITE_KEY = "6LdOB9crAAAAADT4RFruc5sPmzLKIgvJVfL830d4"  # unchanged across every HAR, May-Aug 2026

# Real (non-empty, correctly-extensioned) sample uploads for the Formulario step — the
# server rejects empty files, and the client-side JS rejects a "foto" whose filename
# doesn't end in .jpg (a double extension like photo.jpg.jpeg trips a visible warning
# dialog, confirmed 2026-09-03).
SAMPLE_PHOTO_PATH = os.path.join(WORKING_DIR, "sample_photo.jpg")
SAMPLE_DOCUMENT_PATH = os.path.join(WORKING_DIR, "sample_attachment.pdf")


def _ensure_sample_photo() -> None:
    """FIX (Fase 1): sample_photo.jpg estava em falta na pasta (o README já avisava que é
    obrigatório) e o servidor rejeita upload vazio — melhor gerar um JPEG válido mínimo
    (200x200, cinza) do que deixar o Formulário falhar no meio de um run. Se um dia houver
    foto real, basta substituir o arquivo."""
    if os.path.exists(SAMPLE_PHOTO_PATH) and os.path.getsize(SAMPLE_PHOTO_PATH) > 0:
        return
    try:
        # JPEG mínimo embutido: 200x200px, fundo cinza claro. Sem dependência do Pillow —
        # bytes de um JPEG canônico gerado uma vez e mantido aqui.
        _JPEG_BYTES = bytes.fromhex(
            "ffd8ffe000104a46494600010100000100010000ffdb004300080606070605080707070909"
            "080a0c140d0c0b0b0c1912130f141d1a1f1e1c1c1a1e1e22241e1e22242028202222242028"
            "241e1e241e22222426271f272320222621282a2d2a2d2a282626282b2a2d2a2b2b2b2e2d30"
            "2e2d2b2b2d2a2b2b2bffd9"
        )
        # O hex acima é um cabeçalho JFIF+DHT truncado; na prática um JPEG precisa da
        # estrutura completa. Mais simples e garantido: construir via struct um JPEG
        # monocromático 1x1? Não — 1x1 pode ser rejeitado por validação de dimensões.
        # Abordagem robusta: usar Pillow se disponível (já vem com playwright deps na VPS),
        # senão copiar o PDF de amostra renomeado NÃO serve (extensão .jpg obrigatória).
        try:
            from PIL import Image
        except ImportError:
            logger.warning(
                "[Boot] sample_photo.jpg em falta e Pillow não instalado — o Formulário "
                "pode falhar no upload da foto. Coloque uma sample_photo.jpg na pasta."
            )
            return
        img = Image.new("RGB", (200, 200), (220, 220, 220))
        img.save(SAMPLE_PHOTO_PATH, "JPEG", quality=85)
        logger.warning(
            f"[Boot] sample_photo.jpg não existia — gerada placeholder em "
            f"{SAMPLE_PHOTO_PATH} (substitua por uma foto real se necessário)"
        )
    except Exception as e:
        logger.warning(f"[Boot] Não consegui gerar sample_photo.jpg: {e}")


# Chrome-like headers that match what the real browser sends
BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Encoding": "gzip, deflate, br, zstd",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "Pragma": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "sec-ch-ua": '"Chromium";v="136", "Not-A.Brand";v="24", "Google Chrome";v="136"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

AJAX_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "X-Requested-With": "XMLHttpRequest",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}

QUEST_HEADERS = {
    "Accept": "*/*",
    "Content-Type": "text/plain",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


# ---------------------------------------------------------------------------------
# Load .env if one sits next to this file. In production systemd injects these via
# EnvironmentFile=, so anything already in the environment wins — this only fills gaps,
# which is what makes running the script directly behave the same as the service does.
# Without it the module docstring's "config via .env" is a lie and a direct run dies on
# a missing MACHINE_TOKEN with no hint that the file was never read.
# ---------------------------------------------------------------------------------
def _load_dotenv(path: str = os.path.join(WORKING_DIR, ".env")) -> None:
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except FileNotFoundError:
        logger.debug('[silent] os.environ[key] = val :: FileNotFoundError')
    except Exception as exc:  # a malformed .env must not take the service down
        print(f"warning: could not read {path}: {exc}", file=sys.stderr)


_load_dotenv()


def _resolve_data_file(value: str) -> str:
    """Resolve a relative CREDS_FILE / PROXY_LIST_FILE next to this script (WORKING_DIR)
    so the bot runs the same no matter which directory Python is launched from. Falls
    back to the value as given when nothing matches beside the script (backward
    compatible — an absolute path or a CWD-relative path that already works is untouched).
    Added 2026-12-03 when api_bot was moved into its own folder."""
    if value and not os.path.isabs(value) and not os.path.exists(value):
        beside = os.path.join(WORKING_DIR, value)
        if os.path.exists(beside):
            return beside
    return value


# ---------------------------------------------------------------------------------
# Dashboard machine-API config (same secret/host the extensions + orchestrator use).
# ---------------------------------------------------------------------------------
# FIX (Fase 1): `.strip()` no valor do ambiente — um `NEXT_API_BASE=` vazio no .env deixava
# NEXT_API_BASE = '' (o default só entra quando a variável NÃO EXISTE, não quando é vazia) e
# toda chamada ao dashboard falhava com "Request URL is missing an 'http://' or 'https://'
# protocol" (visto no log 2026-10-26 16:29). Agora: vazio/whitespace cai no default, e o boot
# valida o formato com aviso claro.
NEXT_API_BASE = (
    (os.environ.get("NEXT_API_BASE") or "https://vmi3271966.contaboserver.net:8447")
    .strip()
    .rstrip("/")
)
MACHINE_TOKEN = (os.environ.get("MACHINE_TOKEN") or "").strip()
CONCURRENCY = int(os.environ.get("CONCURRENCY", "5"))
MAX_RETRIES_PER_ACCOUNT = int(os.environ.get("MAX_RETRIES_PER_ACCOUNT", "3"))
# FIX (2026-10-28): Scout pattern — contas "feitiço" descartáveis que só sondam /slots
# e signalizam as contas reais. Usam proxies diferentes das contas reais para que,
# se o IP for bloqueado pelo WAF, as contas reais não sejam afetadas.
# 0 = desativado (comportamento original: qualquer worker pode ser sentinel).
# 1+ = número de workers scout a lançar PRIMEIRO (antes dos workers reais).
CONCURRENCY_SCOUT = int(os.environ.get("CONCURRENCY_SCOUT", "0"))
# (2026-12-04) SCOUT_WATCH=1: a scout logs in ONCE and STAYS on Schedule.jsp polling /slots
# (sentinel watch, every ~WATCH_INTERVAL_FAST_SENTINEL s, keepalive between polls) until
# slots appear — then signals and stops. It only logs in again if its session dies.
# 0 = old behaviour since 2026-11-26: one /slots check per run, then full teardown and a
# fresh login SCOUT_RETRY_DELAY_SECONDS later (a new login every ~1-2 min per scout).
# Note: with SENTINEL_MODE=1 only ONE scout polls at a time; extra scouts wait logged in
# as backups and take over if it dies.
SCOUT_WATCH = os.environ.get("SCOUT_WATCH", "0").lower() not in ("0", "false", "no", "")
POLL_INTERVAL = float(os.environ.get("POLL_INTERVAL", "5"))
POSTO_ID_FALLBACK = os.environ.get(
    "POSTO_ID", "5084"
)  # used only if /api/settings is unreachable
# Force a posto for THIS process, outranking the dashboard's own postoId. The dashboard
# setting is shared with the AdsPower/extension workers, so pointing this bot at a different
# consular post for a test must not be done by editing it — that would silently redirect the
# other path too. Empty (the default) keeps the normal behaviour: the dashboard decides.
POSTO_ID_OVERRIDE = os.environ.get("POSTO_ID_OVERRIDE", "").strip()
# A local ip:port:user:pass list to lease from instead of the dashboard pool.
PROXY_LIST_FILE = _resolve_data_file(os.environ.get("PROXY_LIST_FILE", "").strip())
# FIX (2026-11-27): "i'd like to set separately proxy list file for scout account" —
# scouts cycle through fresh logins every SCOUT_RETRY_DELAY_SECONDS and there can be
# several running at once (CONCURRENCY_SCOUT), so they burn through proxies/IP
# reputation far faster than a real account ever does. A dedicated pool keeps that
# churn off the proxies real (follower) accounts rely on. Empty (default) = scouts
# fall back to sharing PROXY_LIST_FILE above, exactly like before this existed.
PROXY_LIST_FILE_SCOUT = _resolve_data_file(os.environ.get("PROXY_LIST_FILE_SCOUT", "").strip())
# Log in from a real Playwright page rather than the HTTP client (default on).
HYBRID_LOGIN = os.environ.get("HYBRID_LOGIN", "1").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# PURE-HTTP LOGIN FALLBACK (2026-11-26): when the hybrid (real-browser) login fails, the code
# used to unconditionally fall through to step_load_login_page()/step_login() — a pure httpx/
# curl_cffi login with no browser at all. That path can NEVER pass this site's bd.js wall (it
# runs no JS, never gets the bot-detection cookie) — every test this session confirmed it only
# ever returns the bd.js challenge body ("non-json response"), never a real login. So when
# HYBRID_LOGIN is on, that fallback just wastes ~time + an extra proxy connection (sometimes
# enough to tip an already-struggling proxy into benched) for an attempt that cannot succeed.
# Default: skip it. Set HTTP_FALLBACK_AFTER_HYBRID=1 to restore the old unconditional fallback
# (e.g. for a future site/account where bd.js isn't in play).
HTTP_FALLBACK_AFTER_HYBRID = os.environ.get(
    "HTTP_FALLBACK_AFTER_HYBRID", "0"
).lower() not in ("0", "false", "no", "")

# Donut Browser anti-detect
DONUT_API_URL = os.environ.get("DONUT_API_URL", "http://127.0.0.1:10108").rstrip("/")
DONUT_API_TOKEN = os.environ.get("DONUT_API_TOKEN", "").strip()
DONUT_ENABLED = bool(DONUT_API_TOKEN)

# --- BITBROWSER (antidetect browser — substitui Donut) ---
# BitBrowser cobra por PERFIS (não por horas como Donut), tem melhor fingerprint
# (Canvas+WebGL+AudioContext+WebRTC+timezone/geo/lang por IP), e não tem limite
# de instâncias (sem 429 WAYFERN_INSTANCE_LIMIT_REACHED).
# API local: http://127.0.0.1:54345 (porta default do BitBrowser)
BITBROWSER_API_URL = os.environ.get("BITBROWSER_API_URL", "http://127.0.0.1:54345").rstrip("/")
BITBROWSER_ENABLED = os.environ.get("BITBROWSER_ENABLED", "1").lower() not in ("0", "false", "no", "")
ANTIDETECT_PROVIDER = os.environ.get("ANTIDETECT_PROVIDER", "bitbrowser").lower()  # bitbrowser | donut | auto

# Click the page's own reCAPTCHA checkbox before falling back to a solver token.
# FIX (2026-10-26 20:45): desligado por padrão. Motivo: com IP de pool residencial, o clique
# no checkbox QUASE SEMPRE abre o desafio de imagem (o widget só emite token para IPs muito
# limpos), e o desafio fica ABERTO na tela — o "captcha aberto e nada acontecendo" que o
# cliente viu. O caminho que passou 100% nos testes é direto: CapSolver resolve e o token é
# injetado no getResponse(). Para voltar ao comportamento antigo: CAPTCHA_CLICK_FIRST=1.
CAPTCHA_CLICK_FIRST = os.environ.get("CAPTCHA_CLICK_FIRST", "0").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# Seconds to wait for the widget to issue its own token after the checkbox is clicked. The anchor
# iframe advertises anchor-ms=20000&execute-ms=30000, and the human in the 2032 HAR spent 38s
# working through image tiles before userverify — so 12s was never long enough to observe a pass.
CAPTCHA_WIDGET_WAIT_SECONDS = float(os.environ.get("CAPTCHA_WIDGET_WAIT_SECONDS", "60"))
# Refuse to substitute a solver token when the widget produces none. Every successful login in
# every HAR we hold was authenticated with a WIDGET-minted token: reload/replaceimage/userverify/
# clr — the in-page widget's own endpoints — immediately precede each POST /login that returned
# 200. A solver mints its token in the solver's browser, so those calls could never appear in our
# page's log. Without this flag a "click first" run silently becomes an injected-token run the
# moment a challenge appears, which is how the experiment kept not being the experiment.
CAPTCHA_WIDGET_ONLY = os.environ.get("CAPTCHA_WIDGET_ONLY", "0").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# Start the login captcha solve the moment the browser opens, in parallel with page load,
# the bd beacon wait and credential typing (~50-60s observed), instead of only after all of
# that is done. Everything the solve needs (action, URL, proxy) is known up front.
EARLY_LOGIN_CAPTCHA = os.environ.get("EARLY_LOGIN_CAPTCHA", "1").lower() not in (
    "0", "false", "no", "")
# An early token older than this when the form is finally ready is discarded and a fresh
# one solved instead — reCAPTCHA tokens live ~120s and a slow BotDetectorLib challenge can
# keep the form hidden for over a minute. Kept well under 120s: a rejected login round costs
# far more (and heats the IP) than a fresh 5-25s solve.
EARLY_LOGIN_CAPTCHA_MAX_AGE = float(os.environ.get("EARLY_LOGIN_CAPTCHA_MAX_AGE", "60"))
# Keep the logged-in real-Chrome browser open and continue the Questionario/Formulario in
# it, instead of closing it and opening a fresh context with copied cookies. Costs one Chrome
# per in-flight account (more RAM); 0 restores the old close-and-reopen behaviour.
REUSE_LOGIN_BROWSER = os.environ.get("REUSE_LOGIN_BROWSER", "1").lower() not in (
    "0", "false", "no", "")
# Submit the Questionario's answers as the one form POST #btnContinue sends, instead of
# answering its 6 dropdowns one AJAX round-trip at a time (~20s). Falls back to the
# dropdown walk if the Formulario doesn't render. OFF by default until verified: the first
# live test (form.submit() variant) produced a valid application but the getTables beacon
# never fired afterwards — and without that beacon /slots answers an empty stub. The
# current real-click variant has not yet completed a live run.
QUEST_DIRECT_POST = os.environ.get("QUEST_DIRECT_POST", "0").lower() not in (
    "0", "false", "no", "")
# --- Site-down wait (2026-12-02) ---
# When the site answers 5xx (502/503/504 — it shed load this way on 2026-11-27 04:28-04:46),
# workers PARK in place (browser kept open, no captcha solved, no proxy rotated) while ONE
# lightweight probe polls the site; the moment it answers again every parked worker reloads
# and carries on. 0 = old behaviour (a 5xx is just a failed attempt).
WAIT_FOR_SITE_UP = os.environ.get("WAIT_FOR_SITE_UP", "1").lower() not in (
    "0", "false", "no", "")
# This many 5xx hits (from any worker) within SITE_DOWN_WINDOW_SECONDS = site is down. A single
# stray 5xx below the threshold just gets a short pause + one reload.
SITE_DOWN_THRESHOLD = max(1, int(os.environ.get("SITE_DOWN_THRESHOLD", "2")))
SITE_DOWN_WINDOW_SECONDS = float(os.environ.get("SITE_DOWN_WINDOW_SECONDS", "60"))
# Probe cadence while down (+/- 25% jitter) and how many dedicated probe proxies to rotate.
SITE_PROBE_INTERVAL = float(os.environ.get("SITE_PROBE_INTERVAL", "2.0"))
SITE_PROBE_PROXIES = max(0, int(os.environ.get("SITE_PROBE_PROXIES", "2")))
# Give up waiting after this long; the worker then falls back to the old fail/rotate path.
SITE_DOWN_MAX_WAIT_MINUTES = float(os.environ.get("SITE_DOWN_MAX_WAIT_MINUTES", "30"))
# Spread the release so every parked worker does not hit the just-recovered site at once.
SITE_UP_RELEASE_JITTER = float(os.environ.get("SITE_UP_RELEASE_JITTER", "3.0"))
# Seconds to wait for the bot-detection beacon on the login page before typing credentials.
BD_BEACON_WAIT_SECONDS = int(os.environ.get("BD_BEACON_WAIT_SECONDS", "25"))
# Abort the attempt (and rotate the exit IP) when that beacon never fires.
BD_REQUIRE_BEACON = os.environ.get("BD_REQUIRE_BEACON", "0").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# Comma-separated loginUsernames this process may run. Empty = the whole pool.
ONLY_USERNAMES = {
    u.strip() for u in os.environ.get("ONLY_USERNAMES", "").split(",") if u.strip()
}
# Applicant's address town on the Formulario (field f45). second_form_mapping_2.json hardcodes
# PRAIA, which contradicts the form's own pais_residencia whenever residence is not Cape Verde.
# Empty keeps whatever the mapping says.
RESIDENCE_ADDRESS = os.environ.get("RESIDENCE_ADDRESS", "").strip()
COUNTRY_OF_RESIDENCE = os.environ.get("COUNTRY_OF_RESIDENCE", "CPV")
NATIONALITY = os.environ.get("NATIONALITY", "CPV")
DURATION_OF_STAY_DAYS = int(os.environ.get("DURATION_OF_STAY_DAYS", "7"))
# Days from now to declare as the intended arrival. Must exceed this post's booking horizon —
# the Schedule calendar refuses any appointment later than this date.
INTENDED_ARRIVAL_DAYS = int(os.environ.get("INTENDED_ARRIVAL_DAYS", "150"))
LANGUAGE = os.environ.get("LANGUAGE", "PT")

# ---------------------------------------------------------------------------------
# Slot-watch mode. Everything expensive in a run happens BEFORE the slots query: two
# captcha solves, editProfile, the 7-call questionnaire chain, and the Playwright
# Formulario leg, which pulls full page assets through the proxy. Tearing that session
# down after a single /slots query — which is what this bot used to do — spends
# megabytes to buy one instantaneous sample, and an instantaneous sample of an empty
# calendar tells us nothing about when the calendar fills. Holding the arrived session
# and re-querying costs one captcha plus a few KB per sample, so a release becomes
# something we can actually catch, and the sample log becomes a measurement of when
# slots open rather than a guess at it.
# ---------------------------------------------------------------------------------
SLOT_WATCH = os.environ.get("SLOT_WATCH", "1").lower() not in ("0", "false", "no", "")
SLOT_POLL_INTERVAL = float(os.environ.get("SLOT_POLL_INTERVAL", "60"))
# How long a solved schedule captcha token is reused across /slots polls. The site's token
# lifetime is ~120s; renew a little before that.
CAPTCHA_TTL = float(os.environ.get("CAPTCHA_TTL", "100"))
SLOT_WATCH_MAX_MINUTES = float(
    os.environ.get("SLOT_WATCH_MAX_MINUTES", "0")
)  # 0 = until the session dies
SLOT_POLL_CSV = os.path.join(WORKING_DIR, "logs", "slot_poll.csv")

FAKE_FINGERPRINT = os.environ.get("FAKE_FINGERPRINT", "0").lower() in (
    "1",
    "true",
    "yes",
)
CAPTCHA_SEND_ACTION = os.environ.get("CAPTCHA_SEND_ACTION", "0").lower() in (
    "1",
    "true",
    "yes",
)
_SOLVER_RETRIES = int(os.environ.get("SOLVER_RETRIES", "3"))
_SOLVER_BACKOFF = float(os.environ.get("SOLVER_BACKOFF", "4"))
# Hard wall-clock cap on ONE solve (create + polling), so a slow solver API can never freeze
# a login: on 2026-12-02 a single CapSolver task held a login for 5+ min because the old
# "max ~2 minutes" was 40 polls, each allowed a 60s HTTP timeout. On timeout the caller falls
# through to the next solver (CapSolver -> Anti-Captcha). Normal solves take ~5-25s.
CAPTCHA_SOLVE_TIMEOUT = float(os.environ.get("CAPTCHA_SOLVE_TIMEOUT", "120"))
# FIX (2026-12-03) — see solve_captcha():
#   CAPTCHA_PROXY_MODE        "bound" (default): try IP-bound through the proxy first, fall
#                             back to a fresh proxyless solve; "proxyless": never send the proxy.
#   CAPTCHA_PROXIED_TIMEOUT   cap on the through-proxy attempt (default 60s)
#   CAPTCHA_PROXY_SKIP_SECONDS how long a proxy the solver couldn't use goes straight to
#                             proxyless (default 1800)
CAPTCHA_PROXY_MODE = os.environ.get("CAPTCHA_PROXY_MODE", "bound").strip().lower()
CAPTCHA_PROXIED_TIMEOUT = float(os.environ.get("CAPTCHA_PROXIED_TIMEOUT", "60"))
CAPTCHA_PROXY_SKIP_SECONDS = float(os.environ.get("CAPTCHA_PROXY_SKIP_SECONDS", "1800"))
_solver_proxy_skip: Dict[Tuple[str, str], float] = {}
# Per-HTTP-call timeout to the solver API (one hung request must not eat the whole budget).
_SOLVER_HTTP_TIMEOUT = float(os.environ.get("SOLVER_HTTP_TIMEOUT", "15"))
CAPSOLVER_API_KEY = os.environ.get("CAPSOLVER_API_KEY", "")
_anti_raw = os.environ.get("ANTICAPTCHA_API_KEYS", "")
ANTICAPTCHA_API_KEYS = [k.strip() for k in _anti_raw.split(",") if k.strip()]

# =================================================================================
# HAMMER + PAGE-LEVEL RECOVERY + WARMING + SENTINEL + ADAPTIVE POLLING (v4 fusion)
# (Portado do Code B — sem Donut Browser nem extensão Capsolver, que ficam de fora.)
# =================================================================================
# HAMMER: re-fire goNext() up to N times per question when AJAX stalls.
HAMMER_ENABLED = os.environ.get("HAMMER_ENABLED", "1").lower() not in (
    "0", "false", "no", "")
HAMMER_RETRIES = int(os.environ.get("HAMMER_RETRIES", "5"))
HAMMER_BACKOFF_BASE = float(os.environ.get("HAMMER_BACKOFF_BASE", "1.0"))
HAMMER_BACKOFF_JITTER = float(os.environ.get("HAMMER_BACKOFF_JITTER", "0.35"))
HAMMER_NEXT_QUESTION_TIMEOUT = float(
    os.environ.get("HAMMER_NEXT_QUESTION_TIMEOUT", "2.5"))
# HAMMER on the booking POST — retry on transport error / 5xx, NEVER on 200 "já marcado".
HAMMER_BOOKING_RETRIES = int(os.environ.get("HAMMER_BOOKING_RETRIES", "3"))

# PAGE-LEVEL RECOVERY: when HAMMER exhausts on a question, reload the Questionario page and
# restart the questionnaire from Q1. Rides through server flaps (50s down / 60s up cycle).
QUEST_PAGE_RETRIES = int(os.environ.get("QUEST_PAGE_RETRIES", "4"))
QUEST_PAGE_RETRY_BACKOFF_BASE = float(
    os.environ.get("QUEST_PAGE_RETRY_BACKOFF_BASE", "15.0"))
QUEST_PAGE_RETRY_BACKOFF_MAX = float(
    os.environ.get("QUEST_PAGE_RETRY_BACKOFF_MAX", "60.0"))
QUEST_RELOAD_RETRIES = int(os.environ.get("QUEST_RELOAD_RETRIES", "5"))
QUEST_RELOAD_TIMEOUT = float(os.environ.get("QUEST_RELOAD_TIMEOUT", "15.0"))
# RECOVERY DO FORMULÁRIO (2026-11-05): quando o servidor responde com erro
# genérico "Request could not be processed" após o click em #btnContinue,
# tentar recuperar voltando ao Questionário e re-preenchendo.
# 0 = desativado (comportamento antigo: falhar e fazer fresh login)
# 1-5 = número de tentativas de recovery antes de desistir
QUEST_FORM_RECOVERY_RETRIES = int(os.environ.get("QUEST_FORM_RECOVERY_RETRIES", "3"))

# BD-BLOCK BENCH TIME (2026-11-05): bd-blocks são sinal de stress do site,
# não de proxy morta. Reduzir o bench time para bd-blocks permite que as
# proxies voltem mais rápido quando o site estabiliza.
# 0 = usar PROXY_BENCH_SECONDS normal (600s)
# >0 = bench time específico para bd-blocks (recomendado: 120-180s)
BD_BLOCK_BENCH_SECONDS = float(os.environ.get("BD_BLOCK_BENCH_SECONDS", "180"))

# WARMING GATE: hold the session warm with benign Schedule.jsp GETs until SLOT_OPEN_HOUR.
# Embassy opens slots "a partir das 11h" (NOT exactly 11h) — actual releases seen at 11:25/30/45/50.
SLOT_OPEN_HOUR = int(os.environ.get("SLOT_OPEN_HOUR", "11"))
SLOT_OPEN_MINUTE = int(os.environ.get("SLOT_OPEN_MINUTE", "0"))
SLOT_OPEN_TZ = os.environ.get("SLOT_OPEN_TZ", "Europe/Lisbon")
SESSION_WARM_INTERVAL = float(os.environ.get("SESSION_WARM_INTERVAL", "180"))
SESSION_WARM_JITTER = float(os.environ.get("SESSION_WARM_JITTER", "60"))
# (LOGIN_STAGGER_MIN/MAX já existem mais acima — não redefinir.)

# ADAPTIVE POLLING: FAST when server answers, SLOW when flapping.
WATCH_INTERVAL_FAST = float(os.environ.get("WATCH_INTERVAL_FAST", "30"))
WATCH_INTERVAL_SLOW = float(os.environ.get("WATCH_INTERVAL_SLOW", "90"))
WATCH_ERRORS_FOR_SLOW = int(os.environ.get("WATCH_ERRORS_FOR_SLOW", "3"))
WATCH_KEEPLIVE_INTERVAL = float(os.environ.get("WATCH_KEEPLIVE_INTERVAL", "120"))

# SENTINEL MODE: 1 account polls /slots aggressively, others keepalive (zero captchas) until
# the sentinel signals slots-found, then all fire /slots in a staggered burst.
SENTINEL_MODE = os.environ.get("SENTINEL_MODE", "1").lower() not in (
    "0", "false", "no", "")
WATCH_INTERVAL_FAST_SENTINEL = float(
    os.environ.get("WATCH_INTERVAL_FAST_SENTINEL", "15"))
SENTINEL_FOLLOWER_STAGGER_MIN = float(
    os.environ.get("SENTINEL_FOLLOWER_STAGGER_MIN", "0.2"))
SENTINEL_FOLLOWER_STAGGER_MAX = float(
    os.environ.get("SENTINEL_FOLLOWER_STAGGER_MAX", "1.5"))

# FIX (2026-11-26): "the website updated. bot login before slot open, the ip is blocked" —
# a login attempt made this far ahead of slot-open now gets the IP blocked outright, so
# followers (real accounts) can no longer sit logged-in/keepalive-warm waiting for a
# scout's signal the way they used to. New rule (only active when CONCURRENCY_SCOUT > 0):
#   - Scouts run the FULL workflow (login -> formulario -> Schedule.jsp) but only check
#     /slots ONCE per run (no long watch-loop sitting on the calendar page) — if empty,
#     the whole run tears down (fresh login next time) and retries after
#     SCOUT_RETRY_DELAY_SECONDS, forever, instead of parking a session on Schedule.jsp.
#   - Followers do NOT touch the network at all (no login) until a scout's signal
#     confirms slots are actually open right now — see run()'s pre-login wait below.
# The OLD long-watch machinery (_sentinel_watch/_follower_watch/_watch_for_slots) is left
# completely intact for when CONCURRENCY_SCOUT==0 (every account its own independent
# watcher, exactly as before) — it's simply not what scouts/followers use anymore here.
SCOUT_RETRY_DELAY_SECONDS = float(os.environ.get("SCOUT_RETRY_DELAY_SECONDS", "10"))
# Where a scout POSTs the instant it finds slots, so something OUTSIDE this process (e.g.
# the Chrome extension via signal_server.py's GET /status gate) finds out too.
SIGNAL_ACCEPT_URL = os.environ.get("SIGNAL_ACCEPT_URL", "http://localhost:8787/accept")
# FIX (2026-11-26, correction): "the follower accounts will receive from the back-end — i
# don't think each process have to monitor signal". The in-process asyncio.Event
# (_sentinel) only works when the scout and the follower are tasks in the SAME Python
# process sharing one event loop — it would silently never fire across separate
# processes/machines. Followers now poll the SAME backend the scout just POSTed to
# (SIGNAL_STATUS_URL, the GET counterpart of SIGNAL_ACCEPT_URL) instead — exactly the
# mechanism the Chrome extension already uses for its own gate, so one backend now
# coordinates the scout, every follower process, AND the extension.
SIGNAL_STATUS_URL = os.environ.get("SIGNAL_STATUS_URL", "http://localhost:8787/status")
SIGNAL_POLL_INTERVAL_SECONDS = float(os.environ.get("SIGNAL_POLL_INTERVAL_SECONDS", "5"))
# (2026-12-02) Followers WAIT LOGGED IN instead of before login (only with CONCURRENCY_SCOUT>0):
# each real account starts its login FOLLOWER_LOGIN_LEAD_MINUTES before SLOT_OPEN_HOUR:MINUTE
# (SLOT_OPEN_TZ), fills the Questionário, then holds there (dropdown refresh ~every 60s) while
# polling SIGNAL_STATUS_URL; on "1" it continues to Formulário -> Schedule.jsp -> /slots -> book.
# If the backend is already "1" when it starts, it logs in immediately and skips the hold.
# 0 = old behaviour (no network at all until the signal).
FOLLOWER_WAIT_LOGGED_IN = os.environ.get("FOLLOWER_WAIT_LOGGED_IN", "0").lower() not in (
    "0", "false", "no", "")
FOLLOWER_LOGIN_LEAD_MINUTES = float(os.environ.get("FOLLOWER_LOGIN_LEAD_MINUTES", "10"))
# (2026-12-04) Signal-gated followers WITHOUT scouts. Normally the "stay idle until the
# signal backend returns 1, THEN log in" behaviour only turns on with CONCURRENCY_SCOUT>0.
# Set WAIT_SIGNAL_BEFORE_LOGIN=1 to get it with NO local scouts: every real account makes
# zero traffic to the visa site until SIGNAL_STATUS_URL says "1" (a scout on another
# machine, the Chrome extension, or a manual START on the dashboard), then logs in, skips
# the clock-based warm-until-SLOT_OPEN_HOUR wait, and goes straight to watch/slots/book.
# Scouts (is_scout) are unaffected. 0 = old independent per-account behaviour.
WAIT_SIGNAL_BEFORE_LOGIN = os.environ.get("WAIT_SIGNAL_BEFORE_LOGIN", "0").lower() not in (
    "0", "false", "no", "")
# (2026-12-04) The OTHER no-scout signal mode: log in FIRST, then HOLD logged-in on the
# filled Questionário (keepalive reload every QUEST_HOLD_RELOAD_MINUTES) until
# SIGNAL_STATUS_URL returns "1", then continue Formulário -> Schedule.jsp -> slots -> book.
# Use this instead of WAIT_SIGNAL_BEFORE_LOGIN when you want to be already logged in when
# the signal fires (faster at signal time, but opens browsers immediately and risks the
# "logged in too early" IP flag). Set only ONE of the two flags. Scouts are unaffected.
WAIT_SIGNAL_LOGGED_IN = os.environ.get("WAIT_SIGNAL_LOGGED_IN", "0").lower() not in (
    "0", "false", "no", "")
if WAIT_SIGNAL_BEFORE_LOGIN and WAIT_SIGNAL_LOGGED_IN:
    print("WARNING: both WAIT_SIGNAL_BEFORE_LOGIN and WAIT_SIGNAL_LOGGED_IN are set — "
          "they are opposite modes; WAIT_SIGNAL_BEFORE_LOGIN wins (idle before login).",
          file=sys.stderr)
# (2026-12-02) Measured: an IDLE logged-in session dies after 20-30 min (survived 20, dead at
# 30 — server shows the "Perdeu a sessão" page with HTTP 200). The Questionário hold therefore
# does a REAL in-browser reload of the Questionário (+ refill) every this many minutes — a
# genuine server request on the browser's own session. 0 = off.
QUEST_HOLD_RELOAD_MINUTES = float(os.environ.get("QUEST_HOLD_RELOAD_MINUTES", "15"))


def _is_session_lost_text(text: str, url: str = "") -> bool:
    """True if a page/response shows the session is gone. FIX (2026-12-02): an expired session
    is NOT a 302 to the caller — the redirect is followed and the final answer is HTTP 200 with
    "Perdeu a sessão. Volte para a página inicial" (seen live), or the login page. Checking only
    for 302 reported dead sessions as alive."""
    t = (text or "").lower()
    if "perdeu a sess" in t or "session lost" in t:
        return True
    if "authentication.jsp" in (url or "").lower():
        return True
    if "loginformsubmitbutton" in t and "/vistosonline/logout" not in t:
        return True
    return False


def _resp_session_lost(resp) -> bool:
    """_is_session_lost_text for an HTTP response object (curl_cffi / httpx)."""
    try:
        return _is_session_lost_text(resp.text, str(getattr(resp, "url", "") or ""))
    except Exception:
        return False

# --- DECOY MODE + KEEPALIVE PAGE (estratégia sentinela-decoy) ----------------
# DECOY accounts: marcadas com status=decoy no creds_2.csv. Estas contas:
#   • Têm PRIORIDADE para o role de sentinela (poll /slots a cada 15s)
#   • Quando encontram vagas → SIGNAL todos os followers → SAEM (não agendam)
#   • São contas "descartáveis" — só servem para perguntar /slots sem risco de
#     bloquear as contas reais. O IP do decoy pode ser bloqueado sem problema.
#
# REAL accounts: contas que queremos agendar. Estas:
#   • Ficam em modo FOLLOWER (keepalive only, zero captchas, zero /slots polls)
#   • Mantêm a sessão quente com GETs a uma página segura (configurável abaixo)
#   • Quando o decoy sinaliza → refresh Schedule.jsp → fire /slots → agendam
#
# KEEPALIVE_PAGE: que página o follower deve GET para manter a sessão quente.
#   schedule    = Schedule.jsp (default; pode parecer polling ao WAF)
#   questionario = Questionario (mais discreto, não tem /slots)
#   pedidos     = Pedidos (ainda mais discreto, é a lista de pedidos do user)
#   home        = /VistosOnline/ (a home da área autenticada)
# TESTAR qual é mais seguro contra o WAF.
KEEPALIVE_PAGE = os.environ.get("KEEPALIVE_PAGE", "schedule").strip().lower()

# --- FORM HOLD MODE (manter sessão pronta no Formulário) ---------------------
# FIX (2026-10-28): Em vez de submeter o formulário imediatamente e ir para
# Schedule.jsp, o bot fica em HOLD no Formulário (já preenchido, 1 submit de
# distância do calendário). Isto poupa ~60s de questionário quando o signal
# de vagas chega — só precisa de submeter + reCAPTCHA + book.
#
# O problema: o __RequestVerificationToken do formulário pode expirar. Precisamos
# de testar quanto tempo dura (ver logs/formulario_hold.csv após um run de 4h).
#
# Se FORM_HOLD_MODE=1:
#   • Bot faz login + questionário + preenche formulário (NÃO submete)
#   • Fica em hold, fazendo keepalive GETs a KEEPALIVE_PAGE
#   • Quando _sentinel sinaliza vagas → submete formulário → Schedule.jsp → book
#   • Se sessão morrer durante hold → aborta (outer retry reconstrói)
#   • CSV de logging em logs/formulario_hold.csv regista cada keepalive para análise
FORM_HOLD_MODE = os.environ.get("FORM_HOLD_MODE", "0").lower() not in (
    "0", "false", "no", "")
# Tempo máximo de hold em minutos (0 = sem limite, espera até sessão morrer)
FORM_HOLD_MAX_MINUTES = float(os.environ.get("FORM_HOLD_MAX_MINUTES", "240"))
# Intervalo entre keepalive GETs durante o hold (segundos). Default 180s = 3min.
# Mais curto = mais requests = mais risco de WAF. Mais longo = mais risco de sessão expirar.
FORM_KEEPALIVE_INTERVAL = float(os.environ.get("FORM_KEEPALIVE_INTERVAL", "180"))
# CSV onde registar cada keepalive durante o hold (para análise de expiração)
FORM_HOLD_CSV = os.path.join(WORKING_DIR, "logs", "formulario_hold.csv")

# =================================================================================
# STRIKE LOOP (2026-11-05, portado do api_bot_v3) — refresh do Schedule.jsp + novo
# captcha em loop quando o reCAPTCHA responde ReCaptchaError sob stress. Em vez de
# martelar /slots com a página stale (widget grecaptcha já gasto), cada tentativa
# recarrega o Schedule.jsp — o que reminta um widget novo — e resolve um captcha
# fresco, até vagas aparecerem ou o tempo acabar.
#   STRIKE_LOOP=0                  — desliga (comportamento antigo: fast-retry sem refresh)
#   STRIKE_LOOP_MAX_MINUTES=10     — teto de duração de cada ativação do loop
#   STRIKE_LOOP_AFTER_REJECTIONS=3 — recusas seguidas antes de ativar (sentinel/no-watch);
#                                    o follower-burst ativa logo na 3ª recusa do burst
# =================================================================================
STRIKE_LOOP = os.environ.get("STRIKE_LOOP", "1").lower() not in (
    "0", "false", "no", "")
STRIKE_LOOP_MAX_MINUTES = float(os.environ.get("STRIKE_LOOP_MAX_MINUTES", "10"))
STRIKE_LOOP_AFTER_REJECTIONS = int(
    os.environ.get("STRIKE_LOOP_AFTER_REJECTIONS", "3"))

# =================================================================================
# BROWSER MILITAR (2026-11-05, portado do api_bot_v3) — Modo Leve Máximo para o dia
# de agendamento: route interception que bloqueia imagens/fontes/media/analytics
# (-80% tráfego, -70% CPU) mantendo HTML, jQuery, reCAPTCHA e getTables beacon,
# + flags de launch (~30) que cortam extensões, background networking, tradução,
# métricas e animações. BROWSER_MILITAR=0 restaura o comportamento antigo.
# Telemetria P10: cada sessão alimentada ao dia_d_kit (set_light_browser /
# track_light_browser_traffic) e visível no chip "Militar" do dashboard.
# =================================================================================
BROWSER_MILITAR = os.environ.get("BROWSER_MILITAR", "1").lower() not in (
    "0", "false", "no", "")

# =================================================================================
# LOGGING
# =================================================================================
from logging.handlers import RotatingFileHandler


def setup_logging():
    """Console (INFO+, compact) + rotating file (DEBUG+, detailed) — same shape as v2."""
    log_dir = os.path.join(WORKING_DIR, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "api_bot.log")

    _logger = logging.getLogger("VisaAPIv3")
    _logger.setLevel(logging.DEBUG)
    _logger.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s - %(levelname)s - %(message)s", datefmt="%H:%M:%S"
        )
    )
    _logger.addHandler(console_handler)

    file_handler = RotatingFileHandler(
        log_file, maxBytes=10 * 1024 * 1024, backupCount=10, encoding="utf-8"
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(funcName)-30s | L%(lineno)-4d | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    _logger.addHandler(file_handler)

    _logger.info("=" * 80)
    _logger.info("  VISA API BOT v3 (dashboard-integrated) — LOG SESSION STARTED")
    _logger.info(f"  Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    _logger.info(f"  Dashboard: {NEXT_API_BASE}")
    _logger.info("=" * 80)
    return _logger


logger = setup_logging()

# DIA D KIT — módulo de operações especiais (P1-P9 + P10 telemetria DIA-D)
try:
    import dia_d_kit
    logger.info("[DiaD] Módulo carregado — stealth/sniper/captcha-pool/telegram ativos")
except Exception as _e:
    logger.warning(f"[DiaD] Módulo não carregou (non-fatal): {_e}")
    dia_d_kit = None
_ensure_sample_photo()
# ================================================================================
# SUPORTE A ARQUIVO LOCAL DE CONTAS (CREDS_FILE) - Versão Final à Prova de Falhas
# ================================================================================
CREDS_FILE = _resolve_data_file(os.environ.get("CREDS_FILE", "").strip())
_local_accounts: List[dict] = []
_local_account_idx = 0
# FIX (2026-10-28): contas já agendadas (marcadas como 'sucesso' no CSV).
# Preenchido no boot a partir da coluna 'status' do creds_2.csv, e atualizado
# em runtime por _mark_account_as_booked() quando um booking sucede. Isto evita
# reusar contas que já têm agendamento futuro — o site recusa nova aplicação
# para essas contas ("já tem um pedido registado com agendamento futuro").
_booked_usernames: set = set()
# (O scout pattern usa is_scout no CSV, não precisamos de set separado aqui.)


def _load_local_accounts():
    """Lê o CSV de contas. Contas com status='sucesso'/'booked'/'done'/
    'completed' são saltadas (adicionadas a _booked_usernames) — o site
    recusa nova aplicação para contas com agendamento futuro.
    Contas com status='decoy' ou is_scout=1 são marcadas como scout — vão ter
    prioridade para o role de sentinel (poll /slots) sem agendar."""
    global _local_accounts, _booked_usernames
    if not CREDS_FILE or not os.path.exists(CREDS_FILE):
        return
    import csv

    # utf-8-sig remove AUTOMATICAMENTE o caractere invisível (BOM) gerado pelo Excel
    with open(CREDS_FILE, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)

        # Loga os cabeçalhos exatos que o Python está lendo para depuração
        if reader.fieldnames:
            logger.info(
                f"[Local] CSV Headers encontrados no arquivo: {reader.fieldnames}"
            )

        for i, row in enumerate(reader):
            # Normaliza todas as chaves: remove espaços e converte para minúsculas
            # Assim, "\ufeffusername", "Email", " EMAIL " serão todos lidos como "username"
            clean_row = {k.strip().lower(): v for k, v in row.items() if k}

            username = (
                clean_row.get("username")
                or clean_row.get("loginusername")
                or clean_row.get("email")
                or clean_row.get("usuario")
                or clean_row.get("user")
                or clean_row.get("login")
                or f"local_user_{i}"
            )
            username = str(username).strip()

            # FIX (2026-10-28): ler coluna 'status'. Se for 'sucesso'/'booked'/
            # 'done'/'completed', saltar a conta — já tem agendamento futuro.
            status = (clean_row.get("status") or "").strip().lower()
            if status in ("sucesso", "booked", "done", "completed", "agendado"):
                _booked_usernames.add(username)
                logger.info(
                    f"[Local] {username} já tem agendamento (status='{status}') — vai ser saltada"
                )
                continue
            # (O scout pattern detecta is_scout mais abaixo, incluindo status='decoy'.)

            password = (
                clean_row.get("password")
                or clean_row.get("loginpassword")
                or clean_row.get("senha")
                or clean_row.get("pass")
                or "default_pass"
            )

            passport = (
                clean_row.get("passportno")
                or clean_row.get("passport")
                or clean_row.get("passport_number")
                or clean_row.get("passaporte")
                or "A000000"
            )

            email = (
                clean_row.get("email")
                or clean_row.get("username")
                or clean_row.get("mail")
                or f"{username}@local.com"
            )

            first_name = (
                clean_row.get("firstname")
                or clean_row.get("first_name")
                or clean_row.get("nome")
                or "Local"
            )

            last_name = (
                clean_row.get("lastname")
                or clean_row.get("last_name")
                or clean_row.get("sobrenome")
                or "User"
            )

            # FIX (2026-10-28): Scout pattern — contas "feitiço" descartáveis que só
            # sondam /slots e signalizam as contas reais. Marcadas com is_scout=1
            # (ou is_scout=true, ou type=scout) no CSV. Contas scout:
            #   - São sempre SENTINEL (poll /slots, signal aos followers)
            #   - NÃO chamam step_book_appointment (não agendam — só sondam)
            #   - Usam proxies diferentes das contas reais (evitar partilha de IP)
            # Contas reais (default, is_scout=0):
            #   - São sempre FOLLOWER (keepalive-only até signal)
            #   - Chamam step_book_appointment quando signal chega
            is_scout_str = str(
                clean_row.get("is_scout")
                or clean_row.get("scout")
                or clean_row.get("type")
                or ""
            ).strip().lower()
            is_scout = is_scout_str in ("1", "true", "yes", "scout", "y", "feitico")
            # FIX (2026-10-28): também aceitar status='decoy' — reutiliza a coluna
            # 'status' que já existe no CSV do user. Assim não precisa de adicionar
            # uma coluna nova 'is_scout' — basta pôr 'decoy' na coluna status.
            if not is_scout and status == "decoy":
                is_scout = True

            _local_accounts.append(
                {
                    "id": f"local_{i}",
                    "loginUsername": username,
                    "loginPassword": str(password).strip(),
                    "passportNo": str(passport).strip(),
                    "email": str(email).strip(),
                    "firstName": str(first_name).strip(),
                    "lastName": str(last_name).strip(),
                    "is_scout": is_scout,
                }
            )

    # Log separado para scouts vs reais
    scouts = sum(1 for a in _local_accounts if a.get("is_scout"))
    reais = len(_local_accounts) - scouts
    logger.info(
        f"[Local] Loaded {len(_local_accounts)} accounts from {CREDS_FILE}"
        + (f" ({len(_booked_usernames)} já agendadas, saltadas)" if _booked_usernames else "")
        + f" — {scouts} scout(s) + {reais} real(ais)"
    )


def _mark_account_as_booked(username: str) -> bool:
    """FIX (2026-10-28): marca a conta como 'sucesso' no creds_2.csv depois
    de um booking confirmado. Isto persiste entre runs do bot — no próximo
    boot, _load_local_accounts vai saltar contas com status='sucesso'.

    Também adiciona o username a _booked_usernames em memória para o caso
    de claim_account() ser chamado novamente no mesmo run (defensivo — em
    LOCAL mode _local_account_idx já passou o índice da conta, mas em
    dashboard mode a claim pode voltar a acontecer).

    Retorna True se atualizou o CSV, False caso contrário."""
    if not username:
        return False
    # Adicionar ao set em memória primeiro (independente do CSV funcionar)
    _booked_usernames.add(username)
    if not CREDS_FILE or not os.path.exists(CREDS_FILE):
        logger.warning(
            f"[Creds] CREDS_FILE não configurado ou inexistente — não posso marcar "
            f"{username} como booked no CSV (apenas em memória)"
        )
        return False
    try:
        import csv

        # Ler o CSV existente (preserva BOM e ordem das linhas)
        with open(CREDS_FILE, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames or ["username", "password", "status"]
            rows = list(reader)

        # Encontrar a coluna 'status' (case-insensitive, igual ao _load_local_accounts)
        status_key = None
        for k in fieldnames:
            if k and k.strip().lower() == "status":
                status_key = k
                break
        if status_key is None:
            # Adicionar a coluna 'status' se não existir
            status_key = "status"
            fieldnames = list(fieldnames) + [status_key]
            for row in rows:
                row[status_key] = ""

        # Encontrar e atualizar a linha com o username (case-insensitive)
        # Suporta variações de nome de coluna (username, loginUsername, email, etc.)
        username_keys = ("username", "loginusername", "email", "usuario", "user", "login")
        updated = False
        for row in rows:
            # Normaliza como em _load_local_accounts
            clean_row = {k.strip().lower(): v for k, v in row.items() if k}
            row_username = ""
            for uk in username_keys:
                if clean_row.get(uk):
                    row_username = str(clean_row.get(uk)).strip()
                    break
            if row_username == username:
                old_status = row.get(status_key, "")
                row[status_key] = "sucesso"
                updated = True
                logger.info(
                    f"[Creds] {username} marcado como 'sucesso' no {CREDS_FILE} "
                    f"(era: '{old_status}')"
                )
                break

        if not updated:
            logger.warning(
                f"[Creds] {username} não encontrado no CSV — não atualizado "
                f"(apenas em memória)"
            )
            return False

        # Escrever de volta (preserva BOM via utf-8-sig, usa newline='' para evitar
        # duplicação de \r\n no Windows)
        with open(CREDS_FILE, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
        return True
    except Exception as e:
        logger.error(
            f"[Creds] Erro a marcar {username} como booked no CSV: "
            f"{type(e).__name__}: {e}"
        )
        return False


# Chama a função imediatamente após defini-la
_load_local_accounts()


# =================================================================================
# CUSTOM EXCEPTIONS
# =================================================================================
class AlreadyBookedError(Exception):
    """This identity already holds an application with a future appointment.

    Permanent for this account, not transient: the site keys an applicant on the travel
    document, so retrying with the same passport can only be refused again. Burning the
    remaining attempts costs a captcha solve and a full browser pass each, for a verdict the
    server has already given.
    """


class CaptchaBlockedError(Exception):
    """Site blocked this account after too many failed reCAPTCHA attempts — retrying
    is pointless without a cooldown."""

    pass


# =================================================================================
# DASHBOARD MACHINE-API CLIENT
# Same x-socket-secret / endpoint shapes orchestrator.py and the extensions already
# use (src/lib/api-token.ts, src/app/api/account/*, src/app/api/proxy/*).
# =================================================================================
# FIX (Fase 2): conexão reutilizável. Antes cada _dash_request criava um httpx.Client novo
# = handshake TLS completo (~300-800ms) a CADA evento reportado; com reports a cada etapa
# de cada conta isso somava segundos de latência por run e conexões descartadas a cada
# chamada. Um client thread-safe persistente reusa o keep-alive (o event/status são
# chamados de workers asyncio concorrentes — httpx.Client é thread-safe para isso).
_dash_client: Optional[httpx.Client] = None
_dash_client_lock = threading.Lock()


def _get_dash_client() -> httpx.Client:
    global _dash_client
    with _dash_client_lock:
        if _dash_client is None or _dash_client.is_closed:
            _dash_client = httpx.Client(
                timeout=20.0,
                limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
                # verify default (TLS do Contabo é válido); http2 off — não necessário.
            )
        return _dash_client


def _dash_request(
    method: str, path: str, json_body: Optional[dict] = None, timeout: float = 20.0
):
    """Returns (status_code, parsed_json_or_{}). Never raises — best-effort by design,
    mirroring orchestrator.py's _request()/next_get() philosophy."""
    url = NEXT_API_BASE + path
    headers = {"x-socket-secret": MACHINE_TOKEN}
    try:
        resp = _get_dash_client().request(
            method, url, json=json_body, headers=headers, timeout=timeout
        )
        try:
            data = resp.json()
        except Exception:
            data = {}
        return resp.status_code, data
    except Exception as e:
        logger.warning(f"[Dashboard] {method} {path} error: {type(e).__name__}: {e}")
        return 0, {}


def claim_account(scout_only: bool = False) -> Optional[dict]:
    """Claim a conta do pool local (ou dashboard).
    
    FIX (2026-10-28): scout_only=True prioriza contas marcadas como is_scout=True
    no CSV. Isto permite que o main() lance workers scouts PRIMEIRO (antes dos reais),
    garantindo que o SENTINEL seja sempre um scout — protegendo os IPs das contas
    reais (que ficam em keepalive-only até receberem signal).
    
    scout_only=False (default): comportamento original — devolve qualquer conta
    não-booked (real ou scout). Usado quando já não há scouts para lançar.
    """
    global _local_account_idx
    # 1. Se CREDS_FILE estiver configurado e houver contas locais, use-as primeiro
    if CREDS_FILE and _local_account_idx < len(_local_accounts):
        # FIX (2026-10-28): saltar contas em _booked_usernames (já agendadas).
        # Em LOCAL mode o _local_account_idx só avança, mas isto é defensivo —
        # se _mark_account_as_booked adicionou uma conta ao set durante este run
        # (raro, mas possível em concorrência), não a devolvemos ao worker.
        while _local_account_idx < len(_local_accounts):
            acc = _local_accounts[_local_account_idx]
            _local_account_idx += 1
            if acc.get("loginUsername") in _booked_usernames:
                logger.info(
                    f"[Local] Saltando conta já agendada: {acc.get('loginUsername')}"
                )
                continue
            # FIX (2026-10-28): scout_only=True pede SÓ contas scout
            if scout_only and not acc.get("is_scout", False):
                # Não é scout — devolver ao pool para que possa ser claimed por
                # um worker real mais tarde. Para já, skip (continuar a procurar).
                # Vamos voltar atrás no índice para não perder esta conta.
                _local_account_idx -= 1
                return None  # não há mais scouts disponíveis neste momento
            # FIX (2026-10-28): scout_only=False — só devolver scouts se não houver
            # reais disponíveis (já tratado acima). Aqui devolve qualquer conta.
            return acc
        # Todas as contas restantes estão booked ou esgotadas
        return _claim_requeued_account(scout_only)

    # 1b. Fresh CSV accounts used up — hand out failed accounts whose cooldown is over.
    if CREDS_FILE and _local_accounts:
        acc = _claim_requeued_account(scout_only)
        if acc is not None:
            return acc

    # 2. Fallback para o dashboard (comportamento original)
    status, data = _dash_request("GET", "/api/account/claim")
    if status != 200:
        return None
    return data.get("account")


# FIX (2026-12-03): "make failed accounts retry again without restarting". In local CSV
# mode each account used to be claimed ONCE per run (_local_account_idx only advances), so
# an account that used up its MAX_RETRIES_PER_ACCOUNT attempts — or hit the reCAPTCHA block,
# or found no free proxy — sat out until the bot was restarted. Now it goes into this queue
# and is claimed again after a cooldown, once the fresh accounts are handed out.
#   FAILED_ACCOUNT_REQUEUE            1 = on (default), 0 = old behaviour (once per run)
#   FAILED_ACCOUNT_RETRY_DELAY_SECONDS  cooldown after a failed run (default 120)
#   FAILED_ACCOUNT_BLOCKED_DELAY_SECONDS cooldown after a reCAPTCHA block (default 900)
#   FAILED_ACCOUNT_MAX_ROUNDS         extra rounds per account, 0 = unlimited (default)
# Booked / already-has-appointment accounts are never requeued.
FAILED_ACCOUNT_REQUEUE = os.environ.get("FAILED_ACCOUNT_REQUEUE", "1").strip().lower() not in (
    "0", "false", "no", "",
)
FAILED_ACCOUNT_RETRY_DELAY_SECONDS = float(
    os.environ.get("FAILED_ACCOUNT_RETRY_DELAY_SECONDS", "120")
)
FAILED_ACCOUNT_BLOCKED_DELAY_SECONDS = float(
    os.environ.get("FAILED_ACCOUNT_BLOCKED_DELAY_SECONDS", "900")
)
FAILED_ACCOUNT_MAX_ROUNDS = int(os.environ.get("FAILED_ACCOUNT_MAX_ROUNDS", "0"))
_local_retry_queue: List[list] = []  # [ready_at, account]
_requeue_rounds: Dict[str, int] = {}


def _requeue_failed_account(account: dict, delay: float, reason: str) -> bool:
    """Put a failed local-CSV account back in the pool after `delay` seconds."""
    if not (FAILED_ACCOUNT_REQUEUE and CREDS_FILE and _local_accounts):
        return False
    username = account.get("loginUsername", "")
    if not username or username in _booked_usernames:
        return False
    if any(a.get("loginUsername") == username for _, a in _local_retry_queue):
        return False
    rounds = _requeue_rounds.get(username, 0)
    if FAILED_ACCOUNT_MAX_ROUNDS > 0 and rounds >= FAILED_ACCOUNT_MAX_ROUNDS:
        logger.info(
            f"[Local] {username} — {reason}; not requeued "
            f"(FAILED_ACCOUNT_MAX_ROUNDS={FAILED_ACCOUNT_MAX_ROUNDS} reached)"
        )
        return False
    _requeue_rounds[username] = rounds + 1
    _local_retry_queue.append([time.time() + max(0.0, delay), account])
    rounds_label = (
        f"{rounds + 1}/{FAILED_ACCOUNT_MAX_ROUNDS}" if FAILED_ACCOUNT_MAX_ROUNDS > 0
        else f"{rounds + 1}"
    )
    logger.info(
        f"[Local] {username} — {reason}; back in the pool in {delay:.0f}s "
        f"(requeue round {rounds_label})"
    )
    return True


def _claim_requeued_account(scout_only: bool = False) -> Optional[dict]:
    """Oldest requeued account whose cooldown is over (and not booked meanwhile)."""
    now = time.time()
    for ready_at, acc in list(_local_retry_queue):
        if acc.get("loginUsername") in _booked_usernames:
            _local_retry_queue.remove([ready_at, acc])
            continue
        if ready_at > now:
            continue
        if scout_only and not acc.get("is_scout", False):
            continue
        _local_retry_queue.remove([ready_at, acc])
        logger.info(f"[Local] Retrying failed account again: {acc.get('loginUsername')}")
        return acc
    return None


_FILE_PROXIES: List[dict] = []
_FILE_PROXY_N = itertools.count()
# Scouts' own pool, only populated/used when PROXY_LIST_FILE_SCOUT is set — kept
# completely separate from _FILE_PROXIES above so scout churn never eats into the
# proxies real accounts rely on. Bench state (_FILE_BENCH below) is still shared by id,
# which is fine: ids already encode ip:port:user, so a proxy benched here just stays
# benched there too if the exact same entry ever appeared in both files.
_FILE_PROXIES_SCOUT: List[dict] = []
_FILE_PROXY_N_SCOUT = itertools.count()
# file-pool proxy id -> time it was benched. The WAF's block is per-exit-IP, site-specific and
# TEMPORARY: a proxy that stops completing TLS to this origin still serves every other origin,
# and measured recovery is on the order of a minute. So bench, do not retire — a permanent set
# would eat a 93-proxy pool in under an hour and leave it empty while most of it was already well.
_FILE_BENCH: Dict[str, float] = {}
PROXY_BENCH_SECONDS = float(os.environ.get("PROXY_BENCH_SECONDS", "600"))
# FIX (anti rate-limit): espaçamento real entre lançamentos de workers (login stagger).
# O WAF do site respondeu 403 intermitente quando vários logins batem quase juntos.
LOGIN_STAGGER_MIN = float(os.environ.get("LOGIN_STAGGER_MIN", "3.0"))
LOGIN_STAGGER_MAX = float(os.environ.get("LOGIN_STAGGER_MAX", "8.0"))
# FIX (Fase 3): exigir proxy para rodar (default ligado). Ver process_single_account.
REQUIRE_PROXY = os.environ.get("REQUIRE_PROXY", "1").lower() not in (
    "0",
    "false",
    "no",
    "",
)
# FIX (análise 2026-10-26): preferência de data/período no booking. Antes era fixo:
# valid_slots[0] (primeira data mais próxima) + periods[0] (primeiro período do dia).
# Agora configurável:
#   PREFERRED_PERIOD_DESC  — prefere período cujo description contenha isto (ex: "9-10",
#                            "11-12"; vazio = aceita qualquer um, mantém o [0] antigo)
#   PREFERRED_DATE_FROM   — data AAAA-MM-DD a partir da qual preferir (vazio = sem pref)
#   PREFERRED_DATE_TO     — data AAAA-MM-DD até a qual limitar (vazio = sem limite)
# A seleção continua 'primeira data válida' quando não há preferência — comportamento
# antigo preservado por default.
PREFERRED_PERIOD_DESC = os.environ.get("PREFERRED_PERIOD_DESC", "").strip().lower()
PREFERRED_DATE_FROM = os.environ.get("PREFERRED_DATE_FROM", "").strip()
PREFERRED_DATE_TO = os.environ.get("PREFERRED_DATE_TO", "").strip()
# FIX (2026-12-03): "make as many bookings as possible".
#   BOOKING_MAX_SLOT_TRIES — on a refused booking (period full / error page) try the NEXT
#                            date+period at once, in the same session, up to this many
#                            different slots (default 6). Before, one refusal failed the whole
#                            run and the account re-logged in — minutes, by which time the
#                            slots were gone.
#   BOOKING_SPREAD         — 1 (default): each account starts at a different (date, period)
#                            among the first BOOKING_SPREAD_TOP options (stable per username),
#                            so a burst of accounts doesn't all pile onto the same period.
#                            0 = everyone starts at the earliest one (old behaviour).
#   BOOKING_SPREAD_TOP     — how many of the earliest options to spread over (default 4).
#   SAME_SESSION_SLOTS_MINUTES — after the signal, a real account on Schedule.jsp keeps
#                            re-checking slots / re-booking on its SAME logged-in session for
#                            up to this long (default 10) instead of re-logging in after one
#                            failed check (captcha solver error, empty answer, all refused).
SAME_SESSION_SLOTS_MINUTES = float(os.environ.get("SAME_SESSION_SLOTS_MINUTES", "10"))
BOOKING_MAX_SLOT_TRIES = max(1, int(os.environ.get("BOOKING_MAX_SLOT_TRIES", "6")))
BOOKING_SPREAD = os.environ.get("BOOKING_SPREAD", "1").strip().lower() not in ("0", "false", "no", "")
BOOKING_SPREAD_TOP = max(1, int(os.environ.get("BOOKING_SPREAD_TOP", "4")))
# FIX (Fase 1): métricas por etapa — conta início/sucesso/falha por step para achar o
# gargalo real (login? formulário? vagas?) sem ter de grepar o log à mão.
_step_metrics: Dict[str, Dict[str, int]] = {}
_metrics_lock = threading.Lock()
# QoL enterprise: contador global de captchas resolvidos desde o boot (unidade
# de custo da operação — ~$0.002-0.003 cada no CapSolver).
_captcha_count = [0]


def _metrics_record(step: str, outcome: str) -> None:
    """outcome: 'start' | 'ok' | 'fail'"""
    with _metrics_lock:
        m = _step_metrics.setdefault(step, {"start": 0, "ok": 0, "fail": 0})
        m[outcome] = m.get(outcome, 0) + 1
        if step == "captcha" and outcome == "ok":
            _captcha_count[0] += 1


def log_metrics_summary() -> str:
    """Linha compacta: step start/ok/fail + taxa de sucesso. Chamada a cada ciclo."""
    with _metrics_lock:
        if not _step_metrics:
            return "(sem métricas ainda)"
        parts = []
        for step, m in sorted(_step_metrics.items()):
            total = m["ok"] + m["fail"]
            rate = f"{100.0 * m['ok'] / total:.0f}%" if total else "-"
            parts.append(f"{step}: {m['ok']}/{total} ({rate})")
        return " | ".join(parts)


def _load_proxy_file(path: str) -> List[dict]:
    """Parse an ip:port:user:pass list (one per line) into proxy dicts.

    FIX (Fase 1): tolerante a lixo — comentários com `//` ou linhas com porta não numérica
    derrubavam o carregamento INTEIRO da pool com "invalid literal for int() with base 10"
    (visto no log 2026-10-18 18:03), deixando o bot rodar sem proxy nenhum. Agora cada linha
    problemática é ignorada e contada; o carregamento segue com as válidas.
    """
    out: List[dict] = []
    skipped = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw or raw.startswith("#") or raw.startswith("//"):
                continue
            # Aceita também prefixo de esquema comum: http://ip:port:user:pass
            for scheme in ("http://", "https://", "socks5://"):
                if raw.startswith(scheme):
                    raw = raw[len(scheme) :]
                    break
            parts = raw.split(":")
            if len(parts) < 2:
                skipped += 1
                continue
            ip, port_raw = parts[0].strip(), parts[1].strip()
            try:
                port = int(port_raw)
            except ValueError:
                logger.warning(
                    f"[Proxy] {path}: linha inválida ignorada (porta '{port_raw}' "
                    f"não numérica): {raw[:80]}"
                )
                skipped += 1
                continue
            user = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
            pw = parts[3].strip() if len(parts) > 3 and parts[3].strip() else None
            out.append(
                {
                    # FIX (2026-11-25): include the username in the id. Gateway proxies
                    # (e.g. edge1-us.privateproxy.me:8888 with g5639-pt-sid-N-... users) all
                    # share one host:port and differ only by session user; keying on ip:port
                    # alone collapsed all of them into ONE proxy, so one SSLError benched the
                    # whole pool ("All 75 benched") and rotation was stuck on a single session.
                    "id": f"file:{ip}:{port}:{user or ''}",
                    "ip": ip,
                    "port": port,
                    "username": user,
                    "password": pw,
                    "method": "HTTP",
                    "label": "file",
                }
            )
    if skipped:
        logger.warning(
            f"[Proxy] {path}: {skipped} linha(s) inválida(s) ignorada(s), "
            f"{len(out)} proxies carregadas"
        )
    return out


def get_unassigned_proxy(scout: bool = False) -> Optional[dict]:
    """GET /api/proxy/unassigned -> {id, ip, port, username, password, method, label} or None.

    scout=True leases from PROXY_LIST_FILE_SCOUT's separate pool when one is configured —
    keeps a scout's much higher login churn from eating into the proxies real accounts
    rely on. Falls through to the normal PROXY_LIST_FILE pool when no scout-specific file
    is set, i.e. scouts and real accounts share one pool exactly like before this existed."""
    if scout and PROXY_LIST_FILE_SCOUT:
        global _FILE_PROXIES_SCOUT
        if not _FILE_PROXIES_SCOUT:
            try:
                _FILE_PROXIES_SCOUT = _load_proxy_file(PROXY_LIST_FILE_SCOUT)
                logger.info(
                    f"[Proxy] Loaded {len(_FILE_PROXIES_SCOUT)} SCOUT-only proxies from "
                    f"{PROXY_LIST_FILE_SCOUT}"
                )
            except Exception as e:
                logger.error(
                    f"[Proxy] Could not read PROXY_LIST_FILE_SCOUT {PROXY_LIST_FILE_SCOUT}: {e}"
                )
                return None
        now = time.time()
        live_scout = [
            p
            for p in _FILE_PROXIES_SCOUT
            if now - _FILE_BENCH.get(p["id"], 0.0) > PROXY_BENCH_SECONDS
        ]
        if not live_scout:
            soonest = min(_FILE_BENCH.values()) if _FILE_BENCH else now
            logger.error(
                f"[Proxy] All {len(_FILE_PROXIES_SCOUT)} SCOUT file proxies are benched; "
                f"the first comes back in {PROXY_BENCH_SECONDS - (now - soonest):.0f}s"
            )
            return None
        return live_scout[next(_FILE_PROXY_N_SCOUT) % len(live_scout)]
    # PROXY_LIST_FILE takes this process off the shared dashboard pool. The dashboard is also
    # what the AdsPower workers lease from, so switching pools there would move them too, and
    # its 1000+ gateway entries would drown out a 100-proxy pool under test anyway.
    if PROXY_LIST_FILE:
        global _FILE_PROXIES
        if not _FILE_PROXIES:
            try:
                _FILE_PROXIES = _load_proxy_file(PROXY_LIST_FILE)
                logger.info(
                    f"[Proxy] Loaded {len(_FILE_PROXIES)} proxies from {PROXY_LIST_FILE} "
                    f"(dashboard pool not used)"
                )
            except Exception as e:
                logger.error(
                    f"[Proxy] Could not read PROXY_LIST_FILE {PROXY_LIST_FILE}: {e}"
                )
                return None
        now = time.time()
        live = [
            p
            for p in _FILE_PROXIES
            if now - _FILE_BENCH.get(p["id"], 0.0) > PROXY_BENCH_SECONDS
        ]
        if not live:
            soonest = min(_FILE_BENCH.values()) if _FILE_BENCH else now
            logger.error(
                f"[Proxy] All {len(_FILE_PROXIES)} file proxies are benched; the first "
                f"comes back in {PROXY_BENCH_SECONDS - (now - soonest):.0f}s"
            )
            return None
        return live[next(_FILE_PROXY_N) % len(live)]
    # Diagnostic escape hatch. Both call sites already treat a None proxy as "go direct", so this
    # only has to withhold one. For the /slots discriminator the exit IP is not the variable under
    # test — the three probe requests share one session, so it is the differences BETWEEN them that
    # carry the signal — and a gateway returning 502 on every CONNECT blocks the experiment outright.
    if os.getenv("NO_PROXY_DIRECT") == "1":
        return None
    status, data = _dash_request("GET", "/api/proxy/unassigned")
    if status != 200:
        return None
    return data.get("proxy")


def report_event(
    account_id: str,
    event: str,
    detail: Optional[str] = None,
    stage: Optional[str] = None,
    proxy_id: Optional[str] = None,
):
    """POST /api/account/event — best-effort, mirrors main-human/content.js's report().
    `stage` (a WorkerStatus value) is what drives the dashboard's auto-created-per-posto
    Booking/BookingWorker sync; `event == 'booking_success'` with a JSON
    {pdfUrl,date,period} detail is what creates a BookingAppointment — keep that shape
    EXACT, the server parses it."""
    if not account_id or not event:
        return
    body = {"accountId": account_id, "event": str(event)[:80]}
    if detail is not None:
        body["detail"] = str(detail)[:2000]
    if stage:
        body["stage"] = stage
    if proxy_id:
        body["proxyId"] = proxy_id
    _dash_request("POST", "/api/account/event", json_body=body, timeout=15.0)


def report_status(account_id: str, work_status: str):
    """POST /api/account/status — LOGGED_IN / COMPLETED / NOT_LOGGED_IN, same 3 values
    background.js sends. NOT_LOGGED_IN also releases claimedAt server-side."""
    if not account_id:
        return
    _dash_request(
        "POST",
        "/api/account/status",
        json_body={"accountId": account_id, "workStatus": work_status},
        timeout=15.0,
    )


def report_proxy_health(
    proxy_id: Optional[str], healthy: bool, detail: Optional[str] = None
):
    """POST /api/proxy/health — only call this for a genuinely proxy-attributable outcome
    (connect/timeout/proxy-auth failure), never for a generic site rejection, matching the
    accuracy fix made in background.js's postProxyHealth earlier this session."""
    if not proxy_id:
        return
    # File-pool proxies have no dashboard row, so record the verdict in-process instead.
    # Without this a dead entry is handed straight back on the next lease and the same
    # transport error repeats until the account's retries are gone — which is exactly what
    # 46.203.172.7 did: three attempts, three TLS failures, one account burned.
    if proxy_id.startswith("file:"):
        if not healthy:
            _FILE_BENCH[proxy_id] = time.time()
            benched = sum(
                1
                for t in _FILE_BENCH.values()
                if time.time() - t <= PROXY_BENCH_SECONDS
            )
            logger.warning(
                f"[Proxy] {proxy_id} benched for {PROXY_BENCH_SECONDS:.0f}s "
                f"({benched}/{len(_FILE_PROXIES)} out): {str(detail)[:80]}"
            )
        return
    body = {"proxyId": proxy_id, "healthy": bool(healthy)}
    if detail:
        body["detail"] = str(detail)[:2000]
    _dash_request("POST", "/api/proxy/health", json_body=body, timeout=15.0)


# FIX (2026-12-03): "rest blocked proxies for some time instead of wasting time and blocking
# accounts". Live 2026-12-03 07:13-07:15: 59 logins died on net::ERR_CONNECTION_CLOSED (the
# site's WAF drops the TLS handshake of an exit IP it has blocked — 40/49 proxies at once) and
# NOT ONE proxy was benched: a browser-side connection error never reached the bench, so the
# blocked IPs went straight back into rotation for the next account. Now any such error benches
# that exit IP; a repeat offender rests longer (doubling, capped).
PROXY_BLOCK_BENCH_SECONDS = float(os.environ.get("PROXY_BLOCK_BENCH_SECONDS", "1200"))
PROXY_BLOCK_BENCH_MAX_SECONDS = float(os.environ.get("PROXY_BLOCK_BENCH_MAX_SECONDS", "3600"))
# How long an account waits for a rested proxy instead of retrying on a blocked one.
PROXY_WAIT_MAX_SECONDS = float(os.environ.get("PROXY_WAIT_MAX_SECONDS", "600"))
# FIX (2026-12-03): proxy dies after login -> move the session (cookies) to a new proxy
# instead of logging in again. 0 = old behaviour (re-login).
PROXY_SWAP_KEEP_SESSION = os.environ.get("PROXY_SWAP_KEEP_SESSION", "1").lower() not in (
    "0", "false", "no", "")
PROXY_SWAP_MAX_PER_SESSION = int(os.environ.get("PROXY_SWAP_MAX_PER_SESSION", "3"))
_proxy_swap_stats: Dict[str, int] = {"kept": 0, "rejected": 0}


class _SwapAbort(Exception):
    """Internal: a proxy swap was refused by the site (not a proxy failure)."""


def _is_proxy_death(exc: Any) -> bool:
    """True if an error means the exit proxy / its IP is unusable (not the site)."""
    text = str(exc or "")
    return any(m in text for m in _PROXY_BLOCK_MARKERS)


_PROXY_BLOCK_MARKERS = (
    "ERR_CONNECTION_CLOSED", "ERR_CONNECTION_RESET", "ERR_SSL_PROTOCOL_ERROR",
    "ERR_TUNNEL_CONNECTION_FAILED", "ERR_PROXY_CONNECTION_FAILED", "ERR_SOCKET_NOT_CONNECTED",
    "ERR_EMPTY_RESPONSE", "ERR_CONNECTION_TIMED_OUT", "ERR_TIMED_OUT",
    "Connection closed abruptly", "SSL_ERROR_SYSCALL",
    # curl: the proxy itself refused the tunnel (SOAX answers 500 when the port's sticky
    # IP is gone — with "Bind IP" on it keeps answering that until the session ends).
    "CONNECT tunnel failed", "Proxy CONNECT aborted",
    # The WAF's own block page ("Request could not be processed ... IP: x.x.x.x").
    "Request could not be processed", "unable to complete your request",
)
_WAF_BLOCK_PAGE_MARKERS = ("request could not be processed",
                           "unable to complete your request")
_proxy_block_history: Dict[str, Tuple[int, float]] = {}  # pid -> (strikes, last_ts)


def proxy_is_benched(proxy: Optional[dict]) -> bool:
    pid = str((proxy or {}).get("id") or "")
    return bool(pid) and time.time() - _FILE_BENCH.get(pid, 0.0) <= PROXY_BENCH_SECONDS


def note_proxy_blocked(proxy: Optional[dict], detail: Any) -> bool:
    """Bench this exit IP if `detail` is a connection-level block. Returns True if benched."""
    pid = str((proxy or {}).get("id") or "")
    text = str(detail or "")
    if not pid.startswith("file:") or not any(m in text for m in _PROXY_BLOCK_MARKERS):
        return False
    now = time.time()
    strikes, last = _proxy_block_history.get(pid, (0, 0.0))
    strikes = strikes + 1 if now - last < 6 * 3600 else 1
    _proxy_block_history[pid] = (strikes, now)
    rest = min(PROXY_BLOCK_BENCH_MAX_SECONDS, PROXY_BLOCK_BENCH_SECONDS * (2 ** (strikes - 1)))
    # _FILE_BENCH keeps a "benched at" time judged against PROXY_BENCH_SECONDS; shift it so
    # this entry comes back after exactly `rest` seconds.
    _FILE_BENCH[pid] = now - PROXY_BENCH_SECONDS + rest
    out = sum(1 for p in _FILE_PROXIES if proxy_is_benched(p))
    logger.warning(
        f"[Proxy] {proxy.get('ip')}:{proxy.get('port')} blocked by the site "
        f"({text[:60]}) — resting {rest / 60:.0f} min (strike {strikes}; "
        f"{out}/{len(_FILE_PROXIES) or '?'} proxies resting)"
    )
    return True


def get_settings() -> Optional[dict]:
    """GET /api/settings -> {enabled, profileSyncCount, refreshTimerSec, postoId, version,
    adsProfileCount}."""
    status, data = _dash_request("GET", "/api/settings")
    if status != 200:
        return None
    return data


# =================================================================================
# CAPTCHA SOLVER — CapSolver -> Anti-Captcha, proxyless (HAR/incident-validated: proxy
# IP-coherence is NOT required and a proxied attempt just ages the token toward its
# ~120s expiry for no benefit — see the hybrid bot's 2026-05-29 controlled probe).
# =================================================================================
async def solve_captcha(
    api_key: str,
    solver_type: str = "capsolver",
    action: Optional[str] = None,
    website_url: Optional[str] = None,
    proxy: Optional[dict] = None,
) -> Optional[str]:
    """_solve_captcha_inner under a hard CAPTCHA_SOLVE_TIMEOUT wall-clock deadline.
    Returns None on timeout so the caller moves on to its next solver.

    FIX (2026-12-03): measured live — CapSolver solved 10/10 proxyless but only 5/10 through
    our proxies (custom proxy connect failed / 'Failed to solve the captcha: 1001'), and the
    old in-request proxyless fallback after a connect failure ALSO failed 3/3. A failed
    proxied solve returned None and the caller then sat up to 120s on anti-captcha. Now:
    a proxied attempt (capped at CAPTCHA_PROXIED_TIMEOUT) that fails is followed at once by
    a FRESH proxyless solve, and a proxy the solver couldn't use is skipped (straight to
    proxyless) for CAPTCHA_PROXY_SKIP_SECONDS."""
    t0 = time.monotonic()
    pid = str((proxy or {}).get("id") or (f"{(proxy or {}).get('ip')}:{(proxy or {}).get('port')}" if proxy else ""))
    if proxy and pid and time.time() < _solver_proxy_skip.get((solver_type, pid), 0.0):
        logger.debug(f"[Captcha] {solver_type}: {pid} recently unusable by the solver — proxyless")
        proxy = None
    try:
        if proxy and CAPTCHA_PROXY_MODE != "proxyless":
            try:
                tok = await asyncio.wait_for(
                    _solve_captcha_inner(api_key, solver_type, action, website_url, proxy),
                    timeout=min(CAPTCHA_SOLVE_TIMEOUT, CAPTCHA_PROXIED_TIMEOUT),
                )
            except asyncio.TimeoutError:
                tok = None
            if tok:
                return tok
            _solver_proxy_skip[(solver_type, pid)] = time.time() + CAPTCHA_PROXY_SKIP_SECONDS
            logger.warning(
                f"[Captcha] {solver_type}: solve through proxy {proxy.get('ip')} failed after "
                f"{time.monotonic() - t0:.0f}s — fresh proxyless solve now (this proxy goes "
                f"proxyless for {CAPTCHA_PROXY_SKIP_SECONDS / 60:.0f} min)"
            )
        return await asyncio.wait_for(
            _solve_captcha_inner(api_key, solver_type, action, website_url, None),
            timeout=CAPTCHA_SOLVE_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.error(
            f"[Captcha] {solver_type}: no solution within {CAPTCHA_SOLVE_TIMEOUT:.0f}s "
            f"(hard limit) — giving up on this solver"
        )
        _metrics_record("captcha", "timeout")
        return None
    finally:
        logger.debug(f"[Captcha] {solver_type} solve took {time.monotonic() - t0:.1f}s")


async def _solve_captcha_inner(
    api_key: str,
    solver_type: str = "capsolver",
    action: Optional[str] = None,
    website_url: Optional[str] = None,
    proxy: Optional[dict] = None,
) -> Optional[str]:
    """Solve reCAPTCHA Enterprise v2 (visible-challenge task type — HAR-confirmed by
    gRecaptchaResponse token length; a v3 score-only token gets rejected with {"data":{}}).

    IP BINDING (2026-09-20): when a proxy is given, the solver is asked to solve THROUGH that
    same proxy, so the token is minted from the same exit IP that redeems it. reCAPTCHA
    Enterprise scores the minting context, and a token minted on CapSolver's datacenter IP but
    presented by a session on a SOAX residential IP is a textbook mismatch — a valid-but-low-
    score token, which is exactly what a server answers with a defensive stub ({"data":{}} at
    /slots) rather than an outright rejection. A partner implementation built from a real
    successful-booking HAR binds the token this way; ours never did.
    """
    proxied = bool(proxy and proxy.get("ip") and proxy.get("port"))
    if solver_type == "capsolver":
        create_url = "https://api.capsolver.com/createTask"
        result_url = "https://api.capsolver.com/getTaskResult"
        task_type = (
            "ReCaptchaV2EnterpriseTask"
            if proxied
            else "ReCaptchaV2EnterpriseTaskProxyLess"
        )
    else:
        create_url = "https://api.anti-captcha.com/createTask"
        result_url = "https://api.anti-captcha.com/getTaskResult"
        task_type = (
            "RecaptchaV2EnterpriseTask"
            if proxied
            else "RecaptchaV2EnterpriseTaskProxyless"
        )

    url = website_url or f"{BASE_URL}/VistosOnline/Authentication.jsp"

    task = {"type": task_type, "websiteURL": url, "websiteKey": SITE_KEY}
    # The widget markup carries data-action (LOGIN_EVISA on Authentication.jsp, SCHEDULE_EVISA on
    # Schedule.jsp) and the HAR-derived partner implementation always forwards it. An earlier note
    # here argued the opposite from an older reference that sent none; the newer HAR-based one
    # wins. CAPTCHA_SEND_ACTION still forces it off for A/B testing.
    if action and CAPTCHA_SEND_ACTION:
        task["enterprisePayload"] = {"action": action}

    if proxied:
        task["proxyType"] = "http"
        task["proxyAddress"] = proxy["ip"]
        task["proxyPort"] = int(proxy["port"])
        if proxy.get("username"):
            task["proxyLogin"] = proxy["username"]
            # Pass the password through untouched. Semicolons are not padding here — on a SOAX
            # gateway the password IS the session selector ("wifi;fi;" = wifi pool, Finland,
            # empty session id), so stripping the trailing one silently asks for a different
            # exit than the session actually holds, which is precisely the mismatch that makes
            # an Enterprise assessment fail. Verified against CapSolver: "wifi;fi;" sent
            # verbatim solves in ~18s; there is nothing to trim.
            task["proxyPassword"] = proxy.get("password") or ""
        logger.debug(
            f"[Captcha] solving through {proxy['ip']}:{proxy['port']} (token IP-bound)"
        )

    payload = {"clientKey": api_key, "task": task}

    try:
        async with httpx.AsyncClient(timeout=_SOLVER_HTTP_TIMEOUT) as client:
            data = None
            for attempt in range(_SOLVER_RETRIES + 1):
                try:
                    resp = await client.post(create_url, json=payload)
                    data = resp.json()
                except (httpx.TransportError, ValueError) as e:
                    if attempt < _SOLVER_RETRIES:
                        logger.warning(
                            f"[Captcha] Network error creating task ({type(e).__name__}) — "
                            f"retrying [{attempt + 1}/{_SOLVER_RETRIES}]"
                        )
                        await asyncio.sleep(_SOLVER_BACKOFF * (attempt + 1))
                        continue
                    logger.error(
                        f"[Captcha] Network error creating task: {type(e).__name__}"
                    )
                    return None

                if data.get("errorId", 0) != 0:
                    desc = str(data.get("errorDescription", data))
                    # "the server system busy, please try again later" is the solver shedding
                    # load, not a verdict on our request — and one of those was aborting whole
                    # sessions that had already spent a login and an editProfile getting this
                    # far. Wait and ask again. A bad key or an empty balance is not retryable.
                    if attempt < _SOLVER_RETRIES and re.search(
                        r"busy|try again|rate.?limit|timeout|unavailable", desc, re.I
                    ):
                        wait = _SOLVER_BACKOFF * (attempt + 1)
                        logger.warning(
                            f"[Captcha] {solver_type} busy ({desc[:70]}) — retrying in "
                            f"{wait:.0f}s [{attempt + 1}/{_SOLVER_RETRIES}]"
                        )
                        await asyncio.sleep(wait)
                        continue
                    # Some proxy gateways (Webshare's p.webshare.io:80 among them) refuse
                    # connections from the solver's own egress, so the IP-bound task cannot be
                    # created at all. That is a property of the proxy vendor, not of our request
                    # — fall back to a proxyless solve rather than losing the whole session.
                    if proxied and re.search(r"proxy", desc, re.I):
                        # FIX (2026-12-03): the in-request proxyless retry that used to live
                        # here failed 3/3 live ('1001'); solve_captcha() now does a FRESH
                        # proxyless solve instead — just report the failure.
                        logger.warning(
                            f"[Captcha] Solver could not use our proxy ({desc[:80]}) — "
                            f"switching to a fresh proxyless solve"
                        )
                        return None
                    logger.error(f"[Captcha] Create task error: {desc}")
                    return None
                break

            if not data or data.get("errorId", 0) != 0:
                return None

            task_id = data.get("taskId")
            if not task_id:
                logger.error("[Captcha] No taskId returned")
                return None

            logger.info(f"[Captcha] Task created: {task_id}")

            consecutive_errors = 0
            # Bounded by solve_captcha's CAPTCHA_SOLVE_TIMEOUT wall clock, not by this count.
            while True:
                await asyncio.sleep(3)
                try:
                    resp = await client.post(
                        result_url, json={"clientKey": api_key, "taskId": task_id}
                    )
                    result = resp.json()
                    consecutive_errors = 0
                except (httpx.TransportError, ValueError) as e:
                    # any transport failure (timeout, reset, protocol error) or a non-JSON
                    # reply (e.g. a 502 page from the solver) — the task may still be solving
                    consecutive_errors += 1
                    logger.warning(
                        f"[Captcha] Network error polling ({consecutive_errors}x): {type(e).__name__}"
                    )
                    if consecutive_errors >= 3:
                        logger.error(
                            "[Captcha] Too many consecutive network errors, giving up"
                        )
                        return None
                    continue

                status = result.get("status", "")
                if status == "ready":
                    token = result.get("solution", {}).get("gRecaptchaResponse", "")
                    if token:
                        logger.info(f"[Captcha] Solved! Token length: {len(token)}")
                        _metrics_record("captcha", "ok")
                        return token
                elif result.get("errorId", 0) != 0:
                    logger.error(f"[Captcha] Error: {result.get('errorDescription')}")
                    return None
    except Exception as e:
        logger.error(f"[Captcha] Unexpected error: {type(e).__name__}: {e}")
        return None


# =================================================================================
# STAGE MAPPING — mirrors main-human/content.js's computeStage(), adapted to a linear
# step-bot (no "current page" concept, but an analogous "current step" one).
# =================================================================================
def stage_for(step_key: str) -> str:
    return {
        "login": "LOGGING_IN",
        "editprofile": "APPLYING",
        "questionnaire": "APPLYING",
        "formulario": "APPLYING",
        "slots_solving": "POLLING",
        "slots_waiting": "HOLDING",
        "booking": "APPLYING",
        "completed": "COMPLETED",
    }.get(step_key, "IDLE")


class _InPageResponse:
    """Minimal httpx/curl_cffi-shaped response for a fetch() issued inside the live page."""

    class _Req:
        headers: Dict[str, str] = {}

    def __init__(self, status_code: int, text: str):
        self.status_code = status_code
        self.text = text
        self.headers: Dict[str, str] = {}
        self.history: List[object] = []
        self.url = ""
        self.request = _InPageResponse._Req()

    def json(self):
        return json.loads(self.text)


# =================================================================================
# PROXY FAULT CLASSIFICATION + PROVIDER-LEVEL BREAKER
# A failed CONNECT is not automatically this proxy row's fault. Both outages so far were
# ACCOUNT-level and identical across every row: webshare returned `402 / X-Webshare-Reason:
# bandwidthlimit` on every username on 2026-09-05, and SOAX returned `422 "traffic of package
# is spent"` on 2026-09-04. httpx surfaces those as ProxyError with the status in the message.
# Reporting them as per-proxy health walks the entire pool (11k+ rows) into permanent
# retirement one row at a time, since Proxy.healthy is a latch only a human can clear.
# =================================================================================
# httpx raises several distinct types for what is one condition — the path through the
# proxy broke — and a residential gateway produces all of them routinely. A disconnect
# mid-handshake arrives as RemoteProtocolError, NOT ProxyError, so matching only on
# ProxyError lets the most common failure escape to the generic handler and get logged as
# an unexpected bug with a full traceback. Group them.
TRANSPORT_ERRORS = (
    httpx.ProxyError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    # self.session is now a curl_cffi Session (Chrome TLS impersonation) — its exceptions
    # don't subclass httpx's, so the same transport-fault condition needs its own names too.
    curl_exceptions.ProxyError,
    curl_exceptions.ConnectionError,
    curl_exceptions.ConnectTimeout,
    curl_exceptions.ReadTimeout,
    curl_exceptions.Timeout,
    curl_exceptions.CurlError,
)

# How many polls in a row may fail on transport before a watch session is abandoned.
WATCH_MAX_CONSECUTIVE_ERRORS = int(os.environ.get("WATCH_MAX_CONSECUTIVE_ERRORS", "5"))

# ---- CIRCUIT BREAKER: bloqueio GLOBAL do site (anti-captcha-invisível) ----------
# 2026-10-26 22h+: o site passou a recusar o POST /login (bd-block 403) para TODAS as
# saídas — proxies novas, dashboard, IP local direto — e o bot continuou tentando
# cada conta, queimando 1 captcha por tentativa numa noite que nada ia logar.
# Mesmo formato do provider-halt (que já existe e funciona para 402/422 de plano):
# N bd-blocks em janela de M segundos, com P saídas DIFERENTES, disparam um halt global.
_BD_FAULT_WINDOW_S = float(os.environ.get("BD_FAULT_WINDOW_S", "300"))
_BD_FAULT_THRESHOLD = int(os.environ.get("BD_FAULT_THRESHOLD", "4"))
_BD_FAULT_MIN_DISTINCT = int(os.environ.get("BD_FAULT_MIN_DISTINCT", "3"))
_BD_HALT_SECONDS = float(os.environ.get("BD_HALT_SECONDS", "900"))
_bd_faults: List[tuple] = []  # (timestamp, proxy_id) — proxy_id p/ distinct
_bd_halted_until: float = 0.0


def note_bd_block(proxy_id: Optional[str]) -> None:
    global _bd_halted_until
    now = time.time()
    _bd_faults.append((now, proxy_id or "?"))
    del _bd_faults[:-50]
    recent = [(t, p) for t, p in _bd_faults if now - t <= _BD_FAULT_WINDOW_S]
    distinct = len({p for _, p in recent})

    # CIRCUIT BREAKER INTELIGENTE (2026-11-05): se há poucas proxies vivas,
    # baixar o threshold de distinct automaticamente. Isto permite que o
    # circuit breaker dispare mesmo com 1 proxy viva (caso comum quando o
    # site está em stress e benche todas as proxies rapidamente).
    live_proxy_count = (
        len([
            p for p in _FILE_PROXIES
            if time.time() - _FILE_BENCH.get(p["id"], 0.0) > PROXY_BENCH_SECONDS
        ])
        if _FILE_PROXIES
        else 1
    )
    # Se há poucas proxies vivas, aceitar menos distinct (mínimo 1)
    effective_min_distinct = min(_BD_FAULT_MIN_DISTINCT, max(1, live_proxy_count))

    if (
        len(recent) >= _BD_FAULT_THRESHOLD
        and distinct >= effective_min_distinct
        and now >= _bd_halted_until
    ):
        _bd_halted_until = now + _BD_HALT_SECONDS
        logger.error(
            f"[CircuitBreaker] {len(recent)} bd-blocks em {_BD_FAULT_WINDOW_S:.0f}s "
            f"através de {distinct} saídas DIFERENTES (threshold ajustado: "
            f"{effective_min_distinct} porque só {live_proxy_count} proxies vivas) — "
            f"o site está recusando globalmente (janela de manutenção/WAF). "
            f"Pausando logins por {_BD_HALT_SECONDS / 60:.0f} min para não "
            f"queimar captcha à toa. "
        )

def bd_halt_remaining() -> float:
    return max(0.0, _bd_halted_until - time.time())


_PROVIDER_ACCOUNT_STATUSES = (
    "402",
    "407",
    "422",
)  # payment/quota, proxy-auth, provider quota
_PROVIDER_FAULT_WINDOW_S = 60.0
_PROVIDER_FAULT_THRESHOLD = 3
_PROVIDER_HALT_SECONDS = 900.0
_provider_fault_times: List[float] = []
_provider_halted_until: float = 0.0


def classify_proxy_error(exc: Exception) -> str:
    """'account' = provider-wide quota/billing/auth fault (do NOT blame the row);
    'transport' = this specific proxy genuinely failed to carry the connection."""
    msg = str(exc)
    return (
        "account"
        if any(code in msg for code in _PROVIDER_ACCOUNT_STATUSES)
        else "transport"
    )


def note_provider_fault(detail: str) -> None:
    """Record an account-level proxy fault; trip a global halt once they cluster."""
    global _provider_halted_until
    now = time.time()
    _provider_fault_times.append(now)
    del _provider_fault_times[:-50]
    recent = [t for t in _provider_fault_times if now - t <= _PROVIDER_FAULT_WINDOW_S]
    if len(recent) >= _PROVIDER_FAULT_THRESHOLD and now >= _provider_halted_until:
        _provider_halted_until = now + _PROVIDER_HALT_SECONDS
        logger.error(
            f"[Provider] {len(recent)} account-level proxy faults in {_PROVIDER_FAULT_WINDOW_S:.0f}s "
            f"({detail}) — the proxy PLAN is out of quota/credit, not the individual proxies. "
            f"Halting all workers for {_PROVIDER_HALT_SECONDS / 60:.0f} min. Top up the provider account."
        )


def provider_halt_remaining() -> float:
    return max(0.0, _provider_halted_until - time.time())


# =============================================================================
# SITE-DOWN GATE (2026-12-02)
# On 2026-11-27 04:28-04:46 the origin shed load with 503 (BD loader + POST /login). Every
# worker kept failing, rotating proxies and re-solving captchas against a site that could not
# serve anyone. Now: 5xx hits are counted here; past SITE_DOWN_THRESHOLD the site is marked
# down, workers park (browser kept open, nothing spent) and ONE probe polls until it is back.
# =============================================================================
SITE_DOWN_STATUSES = (500, 502, 503, 504)
# Max parks per step (login page load / login POST / Questionario), so a site that keeps
# flapping cannot hold one step forever.
SITE_DOWN_MAX_PARKS_PER_STEP = max(1, int(os.environ.get("SITE_DOWN_MAX_PARKS_PER_STEP", "20")))
# 96-byte static script every real page load requests (see VisaAPIBot._prewarm) and exactly
# the resource that answered 503 during the 2026-11-27 outage — the cheapest, least anomalous
# probe there is. Once it answers 200, Authentication.jsp is checked too (must not be 5xx).
_SITE_PROBE_URL = f"{BASE_URL}/VistosOnline/js/Company/jquery.mCustomPage.concat.min.js"
_SITE_CONFIRM_URL = f"{BASE_URL}/VistosOnline/Authentication.jsp?language=PT"
_site_5xx_times: List[float] = []
_site_down_since: float = 0.0  # 0.0 = up
_site_up_event: Optional[asyncio.Event] = None
_site_probe_task: Optional["asyncio.Task"] = None


def _get_site_up_event() -> asyncio.Event:
    global _site_up_event
    if _site_up_event is None:
        _site_up_event = asyncio.Event()
        _site_up_event.set()
    return _site_up_event


def site_is_down() -> bool:
    return _site_down_since > 0.0


def _mark_site_up(how: str) -> None:
    global _site_down_since
    if not site_is_down():
        return
    took = time.time() - _site_down_since
    _site_down_since = 0.0
    _site_5xx_times.clear()
    _get_site_up_event().set()
    logger.warning(f"[SiteGate] SITE IS BACK after {took:.0f}s ({how}) — releasing parked workers")
    try:
        _append_event("site_up", f"back after {took:.0f}s ({how})")
    except Exception:
        logger.debug("[silent] _append_event(site_up) :: Exception")


def note_site_5xx(where: str, status: Any) -> bool:
    """Record one 5xx answer from the site. Returns True when the site is (now) considered
    down — the caller should park on wait_for_site_up(). False = isolated hit so far."""
    global _site_down_since
    if not WAIT_FOR_SITE_UP:
        return False
    now = time.time()
    _site_5xx_times.append(now)
    del _site_5xx_times[:-50]
    if site_is_down():
        _ensure_site_probe()
        return True
    recent = [t for t in _site_5xx_times if now - t <= SITE_DOWN_WINDOW_SECONDS]
    logger.warning(
        f"[SiteGate] {where} -> HTTP {status} "
        f"({len(recent)}/{SITE_DOWN_THRESHOLD} in {SITE_DOWN_WINDOW_SECONDS:.0f}s)"
    )
    if len(recent) < SITE_DOWN_THRESHOLD:
        return False
    _site_down_since = now
    _get_site_up_event().clear()
    logger.error(
        f"[SiteGate] SITE DOWN ({len(recent)} x 5xx in {SITE_DOWN_WINDOW_SECONDS:.0f}s, last: "
        f"{where} -> {status}). Parking all workers (browsers kept open, no captcha, no proxy "
        f"rotation); probing every ~{SITE_PROBE_INTERVAL:.0f}s"
    )
    try:
        _append_event("site_down", f"{where} -> HTTP {status}")
    except Exception:
        logger.debug("[silent] _append_event(site_down) :: Exception")
    _ensure_site_probe()
    return True


def _ensure_site_probe() -> None:
    global _site_probe_task
    if _site_probe_task is None or _site_probe_task.done():
        _site_probe_task = asyncio.get_running_loop().create_task(_site_probe_loop())


def _probe_once(sess) -> str:
    """One probe round-trip. 'up' | 'down:<status>' | 'blocked:<status>' | 'error:<exc>'.
    Only a 5xx counts as down; a 403 is the WAF judging this probe client, not an outage."""
    try:
        r = sess.get(
            _SITE_PROBE_URL,
            headers={
                "Accept": "*/*",
                "Sec-Fetch-Dest": "script",
                "Sec-Fetch-Mode": "no-cors",
                "Sec-Fetch-Site": "same-origin",
                "Cache-Control": "no-cache",
            },
            timeout=10,
        )
    except Exception as exc:
        return f"error:{type(exc).__name__}"
    if r.status_code in SITE_DOWN_STATUSES or r.status_code >= 500:
        return f"down:{r.status_code}"
    if r.status_code not in (200, 304):
        return f"blocked:{r.status_code}"
    try:
        r2 = sess.get(_SITE_CONFIRM_URL, timeout=15)
    except Exception as exc:
        return f"error:{type(exc).__name__}"
    if r2.status_code >= 500:
        return f"down:{r2.status_code}(page)"
    return "up"


def _make_probe_session(proxy: Optional[dict]):
    proxy_url = None
    if proxy and proxy.get("ip") and proxy.get("port"):
        user = proxy.get("username") or ""
        pwd = proxy.get("password") or ""
        auth = f"{quote(user, safe='')}:{quote(pwd, safe='')}@" if user else ""
        proxy_url = f"http://{auth}{proxy['ip']}:{proxy['port']}"
    return curl_requests.Session(
        impersonate="chrome136",
        proxies={"http": proxy_url, "https": proxy_url} if proxy_url else None,
        timeout=15,
        allow_redirects=True,
        headers=BROWSER_HEADERS,
    )


# A probe exit that errors/gets WAF-answered this many times in a row is swapped out (an
# unreachable probe would otherwise never see the site come back); and every exit is rotated
# after this many probes so one IP never carries the whole polling load of a long outage.
_PROBE_MAX_BAD_IN_ROW = 3
_PROBE_ROTATE_AFTER = 30


def _next_probe_proxy(seen: set) -> Optional[dict]:
    """Main pool first (verified working; the probe is 2 plain GETs a real page load makes
    anyway), then the scout pool. None when both are exhausted (caller goes direct)."""
    for scout in (False, True):
        if scout and not PROXY_LIST_FILE_SCOUT:
            continue
        for _ in range(8):
            try:
                p = get_unassigned_proxy(scout=scout)
            except Exception:
                p = None
            if p and p.get("id") not in seen:
                seen.add(p.get("id"))
                return p
    return None


async def _site_probe_loop() -> None:
    """Poll the site while it is marked down; mark it up on the first good answer."""
    seen: set = set()

    def _new_probe() -> dict:
        p = _next_probe_proxy(seen)
        label = f"{p['ip']}:{p['port']}" if p else "direct"
        return {"label": label, "sess": _make_probe_session(p), "bad": 0, "uses": 0}

    probes = [_new_probe() for _ in range(max(1, SITE_PROBE_PROXIES))]
    logger.info(f"[SiteGate] Probe started via {[p['label'] for p in probes]}")
    n = 0
    last_summary = time.time()
    try:
        while site_is_down():
            i = n % len(probes)
            pr = probes[i]
            n += 1
            pr["uses"] += 1
            res = await asyncio.to_thread(_probe_once, pr["sess"])
            if res == "up":
                _mark_site_up(f"probe #{n} via {pr['label']}")
                break
            logger.debug(f"[SiteGate] probe #{n} via {pr['label']}: {res}")
            pr["bad"] = pr["bad"] + 1 if res.startswith(("error", "blocked")) else 0
            if pr["bad"] >= _PROBE_MAX_BAD_IN_ROW or pr["uses"] >= _PROBE_ROTATE_AFTER:
                why = f"{pr['bad']} bad in a row ({res})" if pr["bad"] else "rotation"
                try:
                    pr["sess"].close()
                except Exception:
                    pass
                probes[i] = _new_probe()
                logger.info(f"[SiteGate] probe exit {pr['label']} swapped -> "
                            f"{probes[i]['label']} ({why})")
            if time.time() - last_summary >= 30:
                last_summary = time.time()
                logger.info(
                    f"[SiteGate] still down after {time.time() - _site_down_since:.0f}s "
                    f"(probe #{n} via {pr['label']}: {res})"
                )
            await asyncio.sleep(SITE_PROBE_INTERVAL * random.uniform(0.75, 1.25))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.error(f"[SiteGate] probe loop crashed: {type(exc).__name__}: {exc}")
    finally:
        for pr in probes:
            try:
                pr["sess"].close()
            except Exception:
                pass


async def wait_for_site_up(tag: str) -> bool:
    """Park while the site is marked down. True = it is up (go on), False = gave up after
    SITE_DOWN_MAX_WAIT_MINUTES (caller falls back to its old fail path)."""
    if not site_is_down():
        return True
    ev = _get_site_up_event()
    t0 = time.time()
    deadline = t0 + SITE_DOWN_MAX_WAIT_MINUTES * 60
    logger.info(f"{tag} [SiteGate] parked — waiting for the site to come back")
    while site_is_down():
        left = deadline - time.time()
        if left <= 0:
            logger.error(
                f"{tag} [SiteGate] site still down after {SITE_DOWN_MAX_WAIT_MINUTES:.0f} min "
                f"— giving up this wait"
            )
            return False
        try:
            await asyncio.wait_for(ev.wait(), timeout=min(15.0, left))
        except asyncio.TimeoutError:
            _ensure_site_probe()  # keep the probe alive if it ever died
    jitter = random.uniform(0.0, SITE_UP_RELEASE_JITTER)
    logger.info(
        f"{tag} [SiteGate] site is back (parked {time.time() - t0:.0f}s) — "
        f"resuming in {jitter:.1f}s"
    )
    await asyncio.sleep(jitter)
    return True


def block_reason(resp: httpx.Response) -> Optional[str]:
    """Identify a bot-detection deny using signals this origin actually emits.

    The standard indicators do not exist here: zero occurrences of Retry-After,
    cf-mitigated, cf-ray, X-RateLimit-*, or any 429 across 691 target-host HAR entries —
    the site is not behind Cloudflare/Akamai and strips its own Server header. What it
    DOES do is 302 the request into /VistosOnline/BD_problm.jsp and serve a 28.5KB
    bilingual block page with 403. Because the client follows redirects, that hop is only
    visible in resp.history, which is why the earlier debug captures recorded the block
    page's URL and not the URL actually requested."""
    for r in list(resp.history) + [resp]:
        loc = r.headers.get("location", "")
        if "BD_problm" in loc or "IsHuman" in loc:
            return f"bd-redirect:{loc}"
    if resp.status_code == 403:
        return "http-403"
    if str(resp.url).find("BD_problm") != -1:
        return "bd-landed"
    return None


def handle_proxy_exception(bot: "VisaAPIBot", exc: Exception, where: str) -> None:
    """Single place that decides whether a connection failure is the proxy's fault."""
    kind = classify_proxy_error(exc)
    if kind == "account":
        note_provider_fault(f"{where}: {type(exc).__name__}: {str(exc)[:120]}")
        logger.error(
            f"[{where}] Provider-account proxy fault ({exc}) — row NOT marked unhealthy"
        )
    else:
        bot._report_proxy_health(False, f"{where}: {type(exc).__name__}")


# =================================================================================
# SHARED PLAYWRIGHT BROWSER (Formulario -> ScheduleController leg — see module docstring)
# One Chromium instance per process, reused across accounts/workers via fresh per-call
# incognito contexts — avoids paying this environment's ~15-25s cold-start cost more than
# once per process lifetime.
# =================================================================================
_playwright_ctx = None
_shared_browser: Optional[Browser] = None
_browser_lock = asyncio.Lock()


class DonutClient:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def _req(self, method, path, body=None, timeout=30):
        import urllib.request, json as _json

        url = self.base + path
        data = _json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            url, data=data, headers=self.headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
                return _json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            raise RuntimeError(
                f"Donut {method} {path} -> {e.code}: {e.read().decode()[:200]}"
            ) from e

    def create_proxy(self, name, host, port, user=None, pw=None):
        body = {
            "name": name,
            "proxy_settings": {"proxy_type": "http", "host": host, "port": int(port)},
        }
        if user:
            body["proxy_settings"]["username"] = user
        if pw:
            body["proxy_settings"]["password"] = pw
        try:
            res = self._req("POST", "/v1/proxies", body)
            return res.get("id") or (res.get("proxy") or {}).get("id")
        except RuntimeError as e:
            # 400 'already exists': reusar o proxy existente pelo GET da lista.
            if "already" in str(e).lower():
                existing = self.list_proxies()
                for p in existing:
                    pname = str(p.get("name", ""))
                    if pname == name:
                        pid = p.get("id")
                        logger.info(f"[Donut] Proxy reusado pelo nome: {pid}")
                        return pid
            raise

    def list_proxies(self):
        """Lista proxies existentes no Donut (best-effort)."""
        try:
            res = self._req("GET", "/v1/proxies")
            # o GET /v1/proxies devolve uma LISTA direta (não dict com chave)
            if isinstance(res, list):
                return res
            return res.get("proxies") or res.get("items") or res.get("data") or []
        except Exception:
            return []

    def create_profile(self, name, proxy_id=None):
        body = {"name": name, "browser": "wayfern", "version": "latest"}
        if proxy_id:
            body["proxy_id"] = proxy_id
        try:
            res = self._req("POST", "/v1/profiles", body)
            return (res.get("profile") or {}).get("id") or res.get("id")
        except RuntimeError as e:
            # 400 PROFILE_NAME_EXISTS: reusar o perfil existente.
            if "exists" in str(e).lower() or "already" in str(e).lower():
                for p in self.list_profiles():
                    if str(p.get("name", "")) == name:
                        pid = p.get("id")
                        logger.info(f"[Donut] Perfil reusado pelo nome: {pid}")
                        return pid
            raise

    def launch(self, profile_id, headless=False):
        res = self._req(
            "POST", f"/v1/profiles/{profile_id}/run", {"headless": headless}, timeout=60
        )
        port = res.get("remote_debugging_port")
        if not port:
            raise RuntimeError(f"no CDP port: {res}")
        return int(port)

    def kill(self, profile_id):
        try:
            self._req("POST", f"/v1/profiles/{profile_id}/kill", timeout=10)
        except Exception:
            logger.debug('[silent] self._req("POST", f"/v1/profiles/{profile_id}/kill", timeout :: Exception')

    def list_profiles(self, name_prefix: str = ""):
        """Lista perfis existentes (para reuso). LANÇA se a API estiver inalcançável
        (get_donut_or_none precisa DISTINGUIR 'vazio' de 'morto')."""
        res = self._req("GET", "/v1/profiles")
        items = res.get("profiles") or res.get("items") or res.get("data") or []
        if name_prefix:
            items = [p for p in items if str(p.get("name", "")).startswith(name_prefix)]
        return items


# =================================================================================
# BITBROWSER CLIENT — substitui Donut para anti-detection de nível profissional
# =================================================================================
# BitBrowser API (local): http://127.0.0.1:54345
#   POST /browser/update  — criar/atualizar perfil (proxy + fingerprint numa só chamada)
#   POST /browser/open    — abrir perfil, retorna ws:// endpoint para CDP
#   POST /browser/close   — fechar perfil
#   POST /browser/list    — listar perfis (page, pageSize)
#   POST /browser/delete  — apagar perfil
#
# Vantagens sobre Donut:
#   - Sem limite de horas (cobra por perfis, não por tempo)
#   - Sem 429 WAYFERN_INSTANCE_LIMIT_REACHED
#   - Fingerprint completo: Canvas + WebGL + AudioContext + WebRTC + timezone/geo/lang por IP
#   - Proxy + fingerprint definidos numa só chamada (vs 2 no Donut)
# =================================================================================

class BitBrowserClient:
    """Cliente para a API local do BitBrowser. Mesma interface do DonutClient."""

    def __init__(self, base_url):
        self.base = base_url.rstrip("/")
        self.headers = {"Content-Type": "application/json"}
        # BitBrowser local API não precisa de token (localhost only)

    def _req(self, method, path, body=None, timeout=60):
        import urllib.request, json as _json
        url = self.base + path
        data = _json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self.headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read().decode()
                return _json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            body_text = e.read().decode()[:300] if e.fp else ""
            raise RuntimeError(f"BitBrowser {method} {path} -> {e.code}: {body_text}") from e
        except urllib.error.URLError as e:
            raise RuntimeError(f"BitBrowser {method} {path} -> URLError: {e}") from e

    def ping(self):
        """Health check — retorna True se a API responde."""
        try:
            self._req("POST", "/browser/list", {"page": 0, "pageSize": 1}, timeout=5)
            return True
        except Exception:
            return False

    def list_profiles(self, name_prefix=""):
        """Lista perfis existentes no BitBrowser."""
        try:
            res = self._req("POST", "/browser/list", {"page": 0, "pageSize": 100}, timeout=10)
            items = (res.get("data") or {}).get("list") or res.get("data") or []
            if isinstance(items, dict):
                items = items.get("list", [])
            if name_prefix:
                items = [p for p in items if str(p.get("name", "")).startswith(name_prefix)]
            return items
        except Exception:
            return []

    def create_profile(self, name, proxy_config=None, username=None):
        """Cria um perfil no BitBrowser com proxy + fingerprint numa só chamada.
        
        proxy_config: dict com {ip, port, username, password} ou None
        Retorna: profile_id (string)
        """
        body = {
            "name": name,
            "remark": f"visa-bot-{username or name}",
            "platform": "https://pedidodevistos.mne.gov.pt",
            "platformIcon": "",
            "url": "",
            "userName": "",
            "password": "",
            "proxyMethod": 2,  # 2 = manual proxy
            "proxyType": "noproxy",
            "browserFingerPrint": {
                "coreVersion": "126",
                "ostype": "PC",
                "os": "Win32",
                "isIpCreateTimeZone": True,
                "isIpCreatePosition": True,
                "isIpCreateLanguage": True,
                "webRTC": "0",           # replace (anti-leak)
                "position": "1",         # allow geolocation
                "canvas": "0",           # noise
                "webGL": "0",            # noise
                "webGLMeta": "0",        # noise
                "audioContext": "0",     # noise
                "mediaDevice": "0",      # noise
                "speechVoices": "0",     # noise
                "hardwareConcurrency": "4",
                "deviceMemory": "8",
                "doNotTrack": "1",
                "clientRectNoiseEnabled": True,
                "portScanProtect": "1",
                "fontType": "2",         # random by service
                "resolutionType": "0",   # follow system
                "devicePixelRatio": 1,
                "disableNotifications": True,
                "disableClipboard": True,
                "abortImage": False,
                "randomFingerprint": False,  # fingerprint estável entre launches
            },
        }

        # Configurar proxy se fornecido
        if proxy_config and proxy_config.get("ip"):
            body["proxyType"] = "socks5"
            body["host"] = proxy_config["ip"]
            body["port"] = int(proxy_config.get("port", 9000))
            if proxy_config.get("username"):
                body["proxyUserName"] = proxy_config["username"]
            if proxy_config.get("password"):
                body["proxyPassword"] = proxy_config["password"]

        try:
            res = self._req("POST", "/browser/update", body, timeout=30)
            # BitBrowser /browser/update pode retornar o ID em vários formatos:
            #   {"success": true, "data": {"id": "xxx"}}
            #   {"success": true, "data": "xxx"}  (data = string ID)
            #   {"success": true, "id": "xxx"}
            # Tentar todos os formatos possíveis
            pid = None
            data = res.get("data")
            if isinstance(data, dict):
                pid = data.get("id")
            elif isinstance(data, str) and data:
                pid = data  # data é o ID diretamente
            if not pid:
                pid = res.get("id")
            # Debug: log da resposta se não encontrámos ID
            if not pid:
                logger.warning(f"[BitBrowser] create_profile response sem ID: {str(res)[:300]}")
                # Tentar encontrar por nome se já existe
                for p in self.list_profiles():
                    if str(p.get("name", "")) == name:
                        pid = p.get("id")
                        logger.info(f"[BitBrowser] Perfil reusado pelo nome: {pid}")
                        break
            if pid:
                logger.info(f"[BitBrowser] Profile ID: {pid}")
            return pid
        except RuntimeError as e:
            # Se perfil já existe, tentar reusar
            if "exists" in str(e).lower() or "already" in str(e).lower() or "duplicate" in str(e).lower():
                for p in self.list_profiles():
                    if str(p.get("name", "")) == name:
                        pid = p.get("id")
                        logger.info(f"[BitBrowser] Perfil reusado (already exists): {pid}")
                        return pid
            raise

    def launch(self, profile_id, headless=False):
        """Abre um perfil no BitBrowser.
        Retorna: WebSocket endpoint (ws://127.0.0.1:PORT/devtools/browser/UUID)
        """
        args = []
        if headless:
            args.append("--headless")
        res = self._req("POST", "/browser/open", {"id": profile_id, "args": args}, timeout=60)
        data = res.get("data", {})
        ws = data.get("ws")
        if not ws:
            raise RuntimeError(f"BitBrowser open: no ws endpoint in response: {res}")
        return ws  # ws://127.0.0.1:PORT/devtools/browser/UUID

    def kill(self, profile_id):
        """Fecha um perfil no BitBrowser."""
        try:
            self._req("POST", "/browser/close", {"id": profile_id}, timeout=10)
        except Exception:
            pass


# FIX (Fase 2): reuso de perfis Donut. Antes cada login criava um proxy NOVO + um perfil NOVO
# ("visa-<user>-<timestamp>") e matava o perfil no finally — ~15s de setup por conta e lixo
# acumulado no Donut. Agora: proxy id é cacheado por endpoint de proxy (a mesma combinação
# ip:port:user:pass vira sempre o mesmo proxy_id) e o perfil é reusado por username. Se o
# launch falhar (perfil corrompido), o perfil é recriado uma vez.
_donut_proxy_ids: Dict[str, str] = {}  # "ip:port:user:pass-hash" -> proxy_id
_donut_profile_ids: Dict[str, str] = {}  # username -> profile_id
_donut_lock = threading.Lock()


_donut = None


_bitbrowser = None


def get_donut():
    """Retorna o cliente antidetect ativo.
    Prioridade: BITBROWSER (se ativo) > DONUT (se ativo) > None
    
    BitBrowser é preferido porque:
    - Sem limite de horas (cobra por perfis)
    - Sem 429 WAYFERN_INSTANCE_LIMIT_REACHED
    - Melhor fingerprint (Canvas+WebGL+Audio+WebRTC+timezone por IP)
    """
    global _donut, _bitbrowser
    
    # 1. Tentar BitBrowser primeiro (preferido)
    if BITBROWSER_ENABLED:
        if _bitbrowser is None:
            try:
                _bitbrowser = BitBrowserClient(BITBROWSER_API_URL)
            except Exception:
                _bitbrowser = None
        if _bitbrowser and _bitbrowser.ping():
            return _bitbrowser
        # BitBrowser não responde — cair para Donut se ativo
    
    # 2. Fallback: Donut
    if DONUT_ENABLED:
        if _donut is None:
            _donut = DonutClient(DONUT_API_URL, DONUT_API_TOKEN)
        return _donut
    
    return None


# FIX (testes locais): quando o Donut está CONFIGURADO mas INALCANÇÁVEL (ex.: rodando o bot
# numa máquina sem o Donut aberto), o login híbrido morria em ~6s sem tentar o Chromium
# local. Agora: se o Donut falhar, cai para o Playwright embutido em vez de abortar.
# FIX (plano free do Donut): a API free cria proxy/perfil mas o /run é pago (402).
# Depois do primeiro 402, lembrar e ir direto ao Chromium local nos próximos logins
# (evita gastar ~11s de create_proxy+create_profile por tentativa até falhar).
_donut_run_blocked_until = 0.0
DONUT_RUN_BLOCK_SECONDS = float(os.environ.get("DONUT_RUN_BLOCK_SECONDS", "3600"))


def get_donut_or_none():
    """get_donut() + ping barato: None se o Donut não responder OU se o /run
    já respondeu 402 (plano free não lança browser via API)."""
    global _donut_run_blocked_until
    donut = get_donut()
    if donut is None:
        return None
    if time.time() < _donut_run_blocked_until:
        return None
    try:
        donut.list_profiles()
        return donut
    except Exception as e:
        logger.warning(
            f"[Donut] API inalcançável ({type(e).__name__}: {str(e)[:80]}) — "
            f"usando o Chromium local em vez do Donut"
        )
        return None


def mark_donut_run_blocked(reason: str = "402"):
    """Bloqueia o caminho Donut por DONUT_RUN_BLOCK_SECONDS.
    
    Chamado quando:
    - /run responde 402 (plano free não lança browser via API)
    - /v1/profiles responde 429 WAYFERN_INSTANCE_LIMIT_REACHED (limite de instâncias
      Wayfern atingido no teu plano Donut — fica suspenso até subires de plano ou
      matares instâncias antigas no dashboard do Donut)
    
    Sem isto, cada login gastava ~6s a criar proxy + tentar criar perfil que falha,
    antes de cair para o Chromium local. Com o circuit breaker, o primeiro 429/402
    suspende o caminho Donut durante DONUT_RUN_BLOCK_SECONDS (default 3600s = 1h),
    poupando esse tempo em todos os logins seguintes.
    """
    global _donut_run_blocked_until
    _donut_run_blocked_until = time.time() + DONUT_RUN_BLOCK_SECONDS
    logger.warning(
        f"[Donut] caminho Donut suspenso por {DONUT_RUN_BLOCK_SECONDS:.0f}s "
        f"(motivo: {reason}); usando o Chromium local"
    )


async def _get_shared_browser() -> Browser:
    global _playwright_ctx, _shared_browser
    async with _browser_lock:
        if _shared_browser is None or not _shared_browser.is_connected():
            _playwright_ctx = await async_playwright().start()
            # headless=False: the known-working reference bot (visa_api_bot.py) runs non-headless
            # and this origin's getTables fingerprint beacon (bs_datefuncs.js) never fired even
            # once across multiple headless runs here (confirmed via an explicit up-to-15s wait —
            # not a timing issue, it simply never triggers). A headless-specific check in that
            # script refusing to fire is the leading explanation. DISPLAY is already available on
            # this host (Xvfb), so no extra setup is needed.
            # === BROWSER MILITAR — flags de launch (2026-11-05, portado do v3) ===
            # Cortam tudo o que não contribui para o fluxo de reserva: extensões,
            # background networking, tradução, métricas, lazy-loading, cache
            # forward/back, e heap JS limitado a 256MB. Imagens/fontes/media/
            # analytics são cortadas em runtime pelo route interception de
            # _setup_lightweight_browser(); estas flags eliminam o resto do custo
            # fixo de cada renderer. BROWSER_MILITAR=0 restaura a lista antiga.
            _militar_args: list = []
            if BROWSER_MILITAR:
                _militar_args = [
                    "--disable-extensions",
                    "--disable-plugins",
                    "--disable-default-apps",
                    "--disable-component-extensions-with-background-pages",
                    "--disable-background-networking",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                    "--disable-features=TranslateUI,Translate",
                    "--disable-features=MediaRouter",
                    "--disable-features=OptimizationHints",
                    "--disable-features=ChromeWhatsNewUI",
                    "--disable-sync",
                    "--disable-default-browser-check",
                    "--disable-prompt-on-repost",
                    "--disable-domain-reliability",
                    "--disable-component-update",
                    "--disable-client-side-phishing-detection",
                    "--disable-hang-monitor",
                    "--metrics-recording-only",
                    "--no-first-run",
                    "--mute-audio",
                    "--blink-settings=imagesEnabled=false",
                    "--disable-features=PaintHolding",
                    "--disable-features=BackForwardCache",
                    "--disable-features=LazyFrameLoading",
                    "--disable-features=CalculateNativeWin",
                    "--js-flags=--max-old-space-size=256",
                ]
            # patchright + real Google Chrome (channel="chrome") is the config that passed
            # BotDetectorLib in the 2026-11-24 PoC. Do NOT add --disable-blink-features=
            # AutomationControlled or --no-sandbox: patchright hides automation itself, and
            # those flags are themselves detectable tells. _militar_args is empty unless
            # BROWSER_MILITAR=1 (keep it 0 until login is confirmed — a clean context is what
            # passed the challenge).
            _shared_browser = await _playwright_ctx.chromium.launch(
                headless=False,
                channel="chrome",
                args=_militar_args,
            )
        return _shared_browser


async def _get_playwright():
    """Return the shared patchright instance, starting it if needed. Used by the hybrid
    login, which launches its OWN persistent context (launch_persistent_context) rather
    than a new_context off the shared browser — patchright's stealth is only reliable with
    a persistent context (the config that passed BotDetectorLib in the 2026-11-24 PoC;
    new_context left the login form unreachable)."""
    global _playwright_ctx
    async with _browser_lock:
        if _playwright_ctx is None:
            _playwright_ctx = await async_playwright().start()
    return _playwright_ctx


# =================================================================================
# SENTINEL COORDINATOR — one account polls /slots, the rest keepalive until signaled
# (Portado do Code B — usado quando SENTINEL_MODE=1.)
# =================================================================================
# Shared across all VisaAPIBot instances in the same process (they share one event loop).
# The sentinel polls /slots aggressively; followers do benign keepalive GETs (zero
# captchas) and wait on the event. When the sentinel finds slots, it sets the event and
# all followers fire /slots simultaneously. If the sentinel dies, it signals "dead" and
# followers hold a re-election (first to claim becomes the new sentinel).
_sentinel: dict = {
    "lock": None,         # asyncio.Lock — lazily initialized (needs a running loop)
    "event": None,        # asyncio.Event — set on slots-found OR sentinel-dead
    "sentinel_id": None,  # account_id of the current sentinel
    "generation": 0,      # increments on each new sentinel election (followers track this)
    "found": False,       # True = sentinel found slots; False = sentinel died / no signal yet
    "slot_data": None,    # the slot list the sentinel found (for logging / reference)
}


def _init_sentinel():
    """Lazily create the asyncio primitives. Must be called from within the event loop."""
    if _sentinel["lock"] is None:
        _sentinel["lock"] = asyncio.Lock()
        _sentinel["event"] = asyncio.Event()


async def _try_claim_sentinel(account_id: str) -> Tuple[bool, int]:
    """Try to become the sentinel. Returns (claimed, current_generation)."""
    _init_sentinel()
    async with _sentinel["lock"]:
        if _sentinel["sentinel_id"] is None:
            _sentinel["sentinel_id"] = account_id
            _sentinel["generation"] += 1
            _sentinel["found"] = False
            _sentinel["slot_data"] = None
            _sentinel["event"].clear()
            return True, _sentinel["generation"]
        return False, _sentinel["generation"]


async def _notify_external_signal(slot_data: list):
    """FIX (2026-11-26): tell something OUTSIDE this process too — e.g. the Chrome
    extension, which polls signal_server.py's GET /status rather than sharing this
    process's asyncio.Event. Best-effort only: a dead/unset backend must never affect
    the in-process follower signal above, which already fired regardless."""
    if not SIGNAL_ACCEPT_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.post(
                SIGNAL_ACCEPT_URL,
                json={"slots": len(slot_data) if slot_data else 0,
                      "device": globals().get("DEVICE_NAME", "")},
                headers=_signal_headers(),
            )
            if r.status_code != 200:
                # e.g. 401 = SIGNAL_TOKEN missing/wrong — the other devices would NOT start
                logger.error(f"[Signal] external backend REFUSED the signal: HTTP {r.status_code}"
                             + (" — check SIGNAL_TOKEN in .env" if r.status_code == 401 else ""))
                return
        logger.info(f"[Signal] Notified external backend ({SIGNAL_ACCEPT_URL})")
    except Exception as exc:
        logger.warning(
            f"[Signal] Could not notify external backend ({SIGNAL_ACCEPT_URL}): "
            f"{type(exc).__name__}: {str(exc)[:100]}"
        )


# Strong refs to fire-and-forget tasks: asyncio only keeps a WEAK ref to a task, so an
# unreferenced one can be garbage-collected before it ever runs.
_bg_tasks: set = set()


def _signal_slots_found(slot_data: list):
    """Sentinel/scout calls this when it finds slots — wakes all in-process followers to
    fire /slots, AND (2026-11-26) best-effort notifies the external signal backend so
    anything outside this process (e.g. the Chrome extension) finds out too.

    FIX (2026-12-02): _sentinel["event"] is created lazily by _init_sentinel(), which only
    the long-watch/form-hold/sentinel-claim paths call. Under the scout setup
    (CONCURRENCY_SCOUT > 0) none of them run, so the event was still None here: the
    .set() raised AttributeError AFTER "found" was set but BEFORE the external notify was
    scheduled — every scout stood down and the backend never heard about the slots
    (followers would wait forever). Init first, and notify before anything else can fail."""
    _init_sentinel()
    _sentinel["found"] = True
    _sentinel["slot_data"] = slot_data
    try:
        t = asyncio.get_running_loop().create_task(_notify_external_signal(slot_data))
        _bg_tasks.add(t)
        t.add_done_callback(_bg_tasks.discard)
    except Exception as exc:
        logger.error(f"[Signal] could not schedule external notify: {exc}")
    _sentinel["event"].set()
    try:
        _append_event("slots_found",
                      f"SLOTS FOUND — {len(slot_data) if slot_data else 0} dates", "", "")
    except Exception:
        pass


async def _check_signal_backend() -> bool:
    """One GET against SIGNAL_STATUS_URL — True only if the body is exactly "1", same
    convention as the Chrome extension's checkGate(). Unreachable counts as "not open
    yet", never as an error to raise."""
    if not SIGNAL_STATUS_URL:
        return True  # not configured — gate is a no-op, same convention as gateUrl
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(SIGNAL_STATUS_URL)
        return r.text.strip() == "1"
    except Exception:
        return False


# =================================================================================
# CENTRAL REPORTING (2026-12-03) — every device reports to the signal server, which is
# the single control room (devices, accounts, bookings, events, pause/resume).
# Best-effort only: an unreachable server never slows down or stops the bot.
# =================================================================================
import socket as _socket  # noqa: E402

DEVICE_NAME = os.environ.get("DEVICE_NAME", "").strip() or _socket.gethostname()
SIGNAL_TOKEN = os.environ.get("SIGNAL_TOKEN", "").strip()
CENTRAL_REPORT_INTERVAL = float(os.environ.get("CENTRAL_REPORT_INTERVAL", "10"))


def _signal_server_base() -> str:
    for u in (SIGNAL_STATUS_URL, SIGNAL_ACCEPT_URL):
        if u and "://" in u:
            scheme, rest = u.split("://", 1)
            return f"{scheme}://{rest.split('/', 1)[0]}"
    return ""


CENTRAL_REPORT_URL = (os.environ.get("CENTRAL_REPORT_URL", "").strip()
                      or (_signal_server_base() + "/api/report" if _signal_server_base() else ""))
_CENTRAL_STARTED_AT = time.time()
_central_pending_bookings: List[dict] = []
_central_wake: Optional[asyncio.Event] = None
# Event types worth showing on the central timeline (per-step chatter stays local).
_CENTRAL_EVENT_TYPES = {
    "slots_found", "site_down", "site_up", "booking_success", "booking_failed",
    "slots_available", "scout_done", "login_failed", "already_booked",
}


def _signal_headers() -> dict:
    return {"X-Signal-Token": SIGNAL_TOKEN} if SIGNAL_TOKEN else {}


def _bot_strategy() -> str:
    if CONCURRENCY_SCOUT > 0:
        return "pre-login" if FOLLOWER_WAIT_LOGGED_IN else "direct-login"
    return "independent (no scouts)"


def central_record_booking(username: str, date: str, period: str, posto_id: str,
                           pdf: bool) -> None:
    """Queue a confirmed booking for the central server; sent on the next report (now)."""
    _central_pending_bookings.append({
        "ts": time.time(), "username": username, "date": str(date or ""),
        "period": str(period or ""), "posto_id": str(posto_id or ""), "pdf": bool(pdf),
    })
    if _central_wake is not None:
        _central_wake.set()


def _central_category(acc_id: str, info: dict, holds: dict) -> str:
    ev = str(info.get("event") or "").lower()
    st = str(info.get("stage") or "").upper()
    hold = holds.get(acc_id)
    if ev == "booking_success" or (st == "COMPLETED" and ev != "scout_done"):
        return "booked"
    if hold is not None:
        return "holding" if not hold.get("phase") else "applying"
    if ev.startswith("awaiting_"):
        return "waiting"
    if "fail" in ev:
        return "failed"
    if st == "LOGGING_IN":
        return "logging_in"
    if st in ("APPLYING", "POLLING"):
        return "applying"
    if st == "HOLDING":
        return "waiting"
    return "other"


def _central_payload(since_ts: float) -> Tuple[dict, float]:
    now = time.time()
    try:
        import dashboard as _d
        holds = dict(getattr(_d, "_quest_hold_state", {}) or {})
        paused = bool(_d.is_paused())
    except Exception:
        holds, paused = {}, False
    accounts, counts = [], {}
    for acc_id, info in list(_live_status.items()):
        cat = _central_category(acc_id, info, holds)
        counts[cat] = counts.get(cat, 0) + 1
        hold = holds.get(acc_id) or {}
        detail = str(info.get("detail") or "")
        if hold.get("phase_detail"):
            detail = f"{hold.get('phase_detail')} | {detail}".strip(" |")
        accounts.append({
            "username": str(info.get("username") or "?"),
            "category": cat,
            "event": str(info.get("event") or ""),
            "detail": detail[:140],
            "age_s": round(now - float(info.get("updated_at") or now), 1),
        })
    events, newest = [], since_ts
    for e in list(_event_buffer):
        ts = float(e.get("ts") or 0)
        if ts <= since_ts:
            continue
        newest = max(newest, ts)
        if e.get("type") in _CENTRAL_EVENT_TYPES:
            events.append({"ts": ts, "type": e.get("type"), "detail": e.get("detail", ""),
                           "username": e.get("username", "")})
    payload = {
        "device": DEVICE_NAME,
        "strategy": _bot_strategy(),
        "version": "2026-12-03",
        "started_at": _CENTRAL_STARTED_AT,
        "slot_open": f"{SLOT_OPEN_HOUR:02d}:{SLOT_OPEN_MINUTE:02d} {SLOT_OPEN_TZ}",
        "concurrency": CONCURRENCY,
        "accounts_loaded": len(globals().get("_local_accounts") or []),
        "accounts": accounts,
        "counts": counts,
        "site": {"down": site_is_down(),
                 "down_for_s": round(now - _site_down_since, 1) if site_is_down() else 0},
        "paused": paused,
        "events": events[-100:],
        "bookings": list(_central_pending_bookings),
    }
    return payload, newest


async def _central_reporter_loop() -> None:
    global _central_wake
    if not CENTRAL_REPORT_URL:
        logger.info("[Central] no signal server configured — central reporting off")
        return
    _central_wake = asyncio.Event()
    since = time.time() - 1
    last_remote_paused: Optional[bool] = None
    fails = 0
    logger.info(f"[Central] reporting as '{DEVICE_NAME}' ({_bot_strategy()}) to "
                f"{CENTRAL_REPORT_URL} every {CENTRAL_REPORT_INTERVAL:.0f}s")
    async with httpx.AsyncClient(timeout=5.0) as client:
        while True:
            try:
                payload, newest = _central_payload(since)
                sent_bookings = len(payload["bookings"])
                r = await client.post(CENTRAL_REPORT_URL, json=payload, headers=_signal_headers())
                if r.status_code == 200:
                    since = newest
                    del _central_pending_bookings[:sent_bookings]
                    if fails:
                        logger.info("[Central] signal server reachable again")
                    fails = 0
                    remote_paused = bool(((r.json() or {}).get("commands") or {}).get("paused"))
                    if remote_paused != last_remote_paused:
                        try:
                            import dashboard as _d
                            if remote_paused and not _d.is_paused():
                                _d.pause_bot()
                                logger.warning("[Central] PAUSED from the signal server — no new "
                                               "accounts will be claimed (running ones continue)")
                            elif not remote_paused and last_remote_paused and _d.is_paused():
                                _d.resume_bot()
                                logger.warning("[Central] RESUMED from the signal server")
                        except Exception as exc:
                            logger.debug(f"[Central] pause/resume not applied: {exc}")
                        last_remote_paused = remote_paused
                else:
                    fails += 1
                    if fails in (1, 10) or fails % 60 == 0:
                        logger.warning(f"[Central] report -> HTTP {r.status_code}"
                                       + (" (wrong/missing SIGNAL_TOKEN?)" if r.status_code == 401 else ""))
            except Exception as exc:
                fails += 1
                if fails in (1, 10) or fails % 60 == 0:
                    logger.warning(f"[Central] report failed ({type(exc).__name__}) — bot continues")
            try:
                await asyncio.wait_for(_central_wake.wait(), timeout=CENTRAL_REPORT_INTERVAL)
            except asyncio.TimeoutError:
                pass
            _central_wake.clear()


async def _wait_for_backend_signal(label: str):
    """FIX (2026-11-26): followers poll the EXTERNAL backend (the same one a scout's
    _notify_external_signal POSTs to) instead of an in-process asyncio.Event — the event
    only works when scout and follower share one Python process/event loop, which isn't
    guaranteed. Blocks until SIGNAL_STATUS_URL returns "1"."""
    logged = False
    while True:
        if await _check_signal_backend():
            return
        if not logged:
            logger.info(f"[Signal] {label}: waiting on {SIGNAL_STATUS_URL} to return \"1\"")
            logged = True
        await asyncio.sleep(SIGNAL_POLL_INTERVAL_SECONDS)


async def _slots_signaled() -> bool:
    """True if slots are confirmed open: an in-process scout found them, or the external
    backend (scout in another process, the extension's START, a manual /set) says "1"."""
    if _sentinel.get("found"):
        return True
    return await _check_signal_backend()


def _follower_quest_hold_enabled(account: dict) -> bool:
    """Should this account log in early and hold on the Questionário for the signal?"""
    if account.get("is_scout", False):
        return False
    # No-scout logged-in-wait mode: hold regardless of CONCURRENCY_SCOUT.
    if WAIT_SIGNAL_LOGGED_IN:
        return True
    # Original scout-era behaviour: only with a scout running to eventually signal.
    return (FORM_HOLD_MODE or FOLLOWER_WAIT_LOGGED_IN) and CONCURRENCY_SCOUT > 0


def _signal_sentinel_dead():
    """Sentinel calls this when its session dies — followers hold a re-election."""
    _sentinel["found"] = False
    _sentinel["event"].set()
    try:
        _append_event("sentinel_dead", "Sentinel died — followers re-electing", "", "")
    except Exception:
        pass


def _release_sentinel_claim(account_id: str):
    """Release the sentinel role so a follower can claim it during re-election."""
    if _sentinel["sentinel_id"] == account_id:
        _sentinel["sentinel_id"] = None


# =================================================================================
# BACKEND COMMUNICATION — state.json (bot → backend) + control.json (backend → bot)
# (Portado do Code B. Permite pausar/resumir o bot do dashboard + forçar signal.)
# =================================================================================
# O dashboard_server.py (backend) é um processo SEPARADO que controla este bot.
# O bot escreve o seu estado em logs/state.json (lido pelo backend).
# O bot lê comandos de logs/control.json (escritos pelo backend: pause, resume, force_signal).
_STATE_FILE = os.path.join(WORKING_DIR, "logs", "state.json")
_CONTROL_FILE = os.path.join(WORKING_DIR, "logs", "control.json")
_bot_paused = False  # set pelo control.json
_start_time_backend = time.time()

# Buffer de eventos (timeline) — partilhado com o state.json
_event_buffer: List[dict] = []
_EVENT_LOCK = threading.Lock()


def _append_event(event_type: str, detail: str, username: str = "", stage: str = ""):
    """Adiciona um evento ao buffer da timeline."""
    evt = {
        "ts": time.time(),
        "type": event_type,
        "detail": (detail or "")[:200],
        "username": username,
        "stage": stage or "",
    }
    with _EVENT_LOCK:
        _event_buffer.append(evt)
        del _event_buffer[:-200:]  # manter últimos 200


def _read_env_for_state() -> dict:
    """Lê o .env para incluir no state.json (tab Settings do dashboard)."""
    env = {}
    try:
        with open(os.path.join(WORKING_DIR, ".env"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                env[key.strip()] = val.strip().strip('"').strip("'")
    except Exception:
        pass
    return env


def _write_state_json():
    """Escreve o estado actual do bot em logs/state.json para o backend ler."""
    try:
        now = time.time()
        accounts = []
        for acc_id, info in _live_status.items():
            accounts.append({
                "id": acc_id,
                "username": info.get("username", "?"),
                "stage": info.get("stage", "-"),
                "event": info.get("event", "-"),
                "detail": (info.get("detail") or "")[:120],
                "age_s": round(now - info.get("updated_at", now), 1),
            })
        accounts.sort(key=lambda a: str(a.get("username") or "~"))

        stage_counts: Dict[str, int] = {}
        for a in accounts:
            s = a["stage"]
            stage_counts[s] = stage_counts.get(s, 0) + 1

        sentinel_state = {
            "sentinel_id": _sentinel.get("sentinel_id"),
            "generation": _sentinel.get("generation", 0),
            "found": _sentinel.get("found", False),
            "has_slot_data": _sentinel.get("slot_data") is not None,
        }
        sentinel_username = None
        if sentinel_state["sentinel_id"]:
            for a in accounts:
                if a["id"] == sentinel_state["sentinel_id"]:
                    sentinel_username = a["username"]
                    break

        with _EVENT_LOCK:
            events = list(_event_buffer[-30:])

        state = {
            "ts": now,
            "uptime_s": round(now - _start_time_backend, 1),
            "accounts": accounts,
            "accounts_total": len(accounts),
            "stage_counts": stage_counts,
            "sentinel": sentinel_state,
            "sentinel_username": sentinel_username,
            "events": events,
            "paused": _bot_paused,
            "env": _read_env_for_state(),
        }
        # Escrita atómica (escrever num temp e renomear)
        tmp = _STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, default=str)
        os.rename(tmp, _STATE_FILE)
    except Exception as e:
        logger.debug(f"[State] erro ao escrever state.json: {e}")


def _read_control_json():
    """Lê comandos do backend de logs/control.json e executa-os."""
    global _bot_paused
    try:
        if not os.path.exists(_CONTROL_FILE):
            return
        with open(_CONTROL_FILE, "r", encoding="utf-8") as f:
            cmd = json.load(f)
        if cmd.get("processed"):
            return
        action = cmd.get("action", "")
        logger.info(f"[Control] Comando recebido do backend: {action}")

        if action == "pause":
            _bot_paused = True
            _append_event("control", "BOT PAUSED via dashboard — não vai claim novas contas", "", "")
            logger.info("[Control] Bot PAUSED — não vai claim novas contas")

        elif action == "resume":
            _bot_paused = False
            _append_event("control", "BOT RESUMED via dashboard — a claim novas contas", "", "")
            logger.info("[Control] Bot RESUMED — a claim novas contas")

        elif action == "force_signal":
            # Forçar o sinal 'slots found' da sentinela
            if _sentinel.get("event") is not None:
                _sentinel["found"] = True
                _sentinel["slot_data"] = []
                _sentinel["event"].set()
                _append_event("control",
                              "FORCE SIGNAL disparado — todos os followers vão disparar /slots", "", "")
                logger.info("[Control] FORCE SIGNAL disparado via dashboard")
            else:
                logger.warning("[Control] Não há sentinela ativa para forçar signal")

        elif action == "force_reelection":
            # Forçar a morte da sentinela atual
            if _sentinel.get("event") is not None:
                old = _sentinel.get("sentinel_id", "?")
                _sentinel["found"] = False
                _sentinel["sentinel_id"] = None
                _sentinel["event"].set()
                _append_event("control",
                              f"FORCE RE-ELECTION — sentinela {old} morta, followers vão re-eleger", "", "")
                logger.info(f"[Control] FORCE RE-ELECTION — sentinela {old} morta via dashboard")
            else:
                logger.warning("[Control] Não há sentinela ativa para re-eleição")

        # Marcar como processado
        cmd["processed"] = True
        cmd["processed_at"] = time.time()
        with open(_CONTROL_FILE, "w", encoding="utf-8") as f:
            json.dump(cmd, f)

    except Exception as e:
        logger.debug(f"[Control] erro ao ler control.json: {e}")


# =================================================================================
# MAIN BOT CLASS
# =================================================================================
class VisaAPIBot:
    """Pure API visa appointment bot — no browser needed."""

    def __init__(self, account: dict, proxy: Optional[dict] = None):
        self.account = account
        self.proxy = proxy
        self.session = (
            None  # curl_cffi.requests.Session (Chrome TLS impersonation) once created
        )

        self.language = LANGUAGE
        self.consular_post_id = str(
            POSTO_ID_OVERRIDE or get_settings_posto_id() or POSTO_ID_FALLBACK
        )
        self.nationality = NATIONALITY
        self.country_of_residence = COUNTRY_OF_RESIDENCE
        self.duration_of_stay = DURATION_OF_STAY_DAYS
        # Default intended arrival: ~3 weeks out, matching the HAR/config precedent of a
        # near-future placeholder date; a real appointment date is picked in Step 7 from
        # whatever the site actually offers.
        # The Schedule page enforces "The schedule date must be prior to date of arrival"
        # (validarDataChegada), comparing every offered day against the arrival date THIS form
        # submits. Lyon's earliest offered appointment sits ~32-35 days out and its calendar runs
        # more than a year ahead, so an arrival 21 days from now puts every bookable day past the
        # deadline and the calendar comes back with nothing selectable. Give the appointment room:
        # far beyond the booking horizon, still inside the 6-month window a short-stay application
        # is accepted in.
        self.intended_date = (
            datetime.now() + timedelta(days=INTENDED_ARRIVAL_DAYS)
        ).strftime("%Y/%m/%d")

        self.capsolver_key = CAPSOLVER_API_KEY
        self.anticaptcha_keys = ANTICAPTCHA_API_KEYS

        # The visa product the questionnaire resolves to. step_fill_formulario builds the form
        # before it walks the questionnaire, so this has to exist from the start; the real values
        # overwrite it once the Questionario page exposes them.
        self._quest_hidden: Dict[str, str] = {
            "tipo_visto": "C",
            "tipo_visto_desc": "VISTO DE CURTA DURAÇÃO",
            "class_visto": "SCH",
            "cod_estada": "10",
            "id_visto_doc": "36",
        }
        # FIX (2026-10-28): guardar form_fields para re-preenchimento durante hold.
        # Se a sessão do formulário expirar, o bot pode re-preencher sem re-login.
        self._form_fields: Dict[str, str] = {}
        # FIX (2026-10-28): guardar quest_submit_fields para re-preenchimento.
        self._quest_submit_fields: Dict[str, str] = {}

        # FIX (2026-10-28): flag de evidência de bloqueio do WAF/site. Só é
        # setada quando _log_login_resp vê 403 no POST /login. Usada pelo
        # run() para decidir se marca a conta em _hybrid_failed_accounts —
        # antes, a marcação acontecia em qualquer falha do híbrido (incluindo
        # o bug do duplo submit, que fazia o fetch in-page gastar o token duas
        # vezes), marcando contas prematuramente.
        self._hybrid_block_evidence: bool = False

    # ---- dashboard reporting -----------------------------------------------------
    def _report(
        self, event: str, detail: Optional[str] = None, stage: Optional[str] = None
    ):
        username = self.account.get("loginUsername", "?")
        # Uniform, greppable status line — every single thing reported to the dashboard is
        # ALSO visible locally in this exact same shape (`grep '\[STATUS\]' logs/api_bot.log`
        # or `tail -f` the console), independent of dashboard reachability.
        logger.info(
            f"[STATUS] {username} | stage={stage or '-'} | event={event} | detail={(detail or '')[:150]}"
        )
        _update_live_status(self.account.get("id"), username, stage, event, detail)
        try:
            report_event(
                self.account.get("id"),
                event,
                detail=detail,
                stage=stage,
                proxy_id=self.proxy.get("id") if self.proxy else None,
            )
        except Exception:
            logger.debug(f"[Report] failed to report '{event}'", exc_info=True)

    def _report_proxy_health(self, healthy: bool, detail: Optional[str] = None):
        try:
            report_proxy_health(
                self.proxy.get("id") if self.proxy else None, healthy, detail
            )
        except Exception:
            logger.debug("[Report] failed to report proxy health", exc_info=True)

    # ---- session / proxy -----------------------------------------------------------
    def _proxy_url(self) -> Optional[str]:
        if not self.proxy or not self.proxy.get("ip") or not self.proxy.get("port"):
            return None
        ip = self.proxy["ip"]
        port = self.proxy["port"]
        user = self.proxy.get("username") or ""
        pwd = self.proxy.get("password") or ""
        if user:
            return f"http://{quote(user, safe='')}:{quote(pwd, safe='')}@{ip}:{port}"
        return f"http://{ip}:{port}"

    def _create_session(self):
        proxy_url = self._proxy_url()
        if proxy_url:
            logger.info(
                f"[Session] Using proxy: {self.proxy['ip']}:{self.proxy['port']}"
            )
        # curl_cffi impersonates Chrome's TLS/JA3 handshake (BoringSSL) instead of httpx's
        # plain OpenSSL one. Confirmed 2026-09-18 against a known-working reference bot
        # (visa_api_bot.py) whose own author's comment names the exact mechanism: this
        # origin's DataDome layer (bs_datefuncs.js / "bd.js") distinguishes an httpx client
        # from the real Chromium that did the Formulario leg, and rather than blocking
        # outright it silently degrades the highest-value endpoint (/slots) to a canned
        # {"data":{}} stub instead of real inventory — which is exactly the symptom this
        # bot has been stuck on (0/317 real responses, ruled out as genuinely-empty by
        # disabling the separate FAKE_FINGERPRINT beacon, which made no difference).
        # chrome146, not chrome110: BROWSER_HEADERS announces Chrome/146 and sec-ch-ua v="146",
        # so impersonating 110's TLS/JA3 handed this origin a handshake and a set of headers that
        # name two different browsers. curl_cffi 0.15 ships a chrome146 target; use it so the
        # transport and what it claims to be agree.
        client = curl_requests.Session(
            impersonate="chrome136",
            proxies={"http": proxy_url, "https": proxy_url} if proxy_url else None,
            timeout=60,
            allow_redirects=True,
            headers=BROWSER_HEADERS,
        )
        return client

    def _prewarm(self, why: str) -> None:
        """Touch a tiny cached static asset so a live pooled connection exists before a
        latency-critical POST. 96 bytes with an ETag, and it is a file every real page load
        already requests, so it is both the cheapest and the least anomalous probe available
        on this origin. Never fatal — this is an optimisation, not a step."""
        try:
            t0 = time.monotonic()
            r = self.session.get(
                f"{BASE_URL}/VistosOnline/js/Company/jquery.mCustomPage.concat.min.js",
                headers={
                    "Accept": "*/*",
                    "Sec-Fetch-Dest": "script",
                    "Sec-Fetch-Mode": "no-cors",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            logger.debug(
                f"[Prewarm] {why}: {r.status_code} in {(time.monotonic() - t0) * 1000:.0f}ms"
            )
        except Exception as e:
            logger.debug(f"[Prewarm] {why} failed (non-fatal): {type(e).__name__}: {e}")

    async def _wait_out_5xx(self, where: str, status: Any) -> bool:
        """The site answered `status` (5xx) at `where`. Returns True when the caller should
        reload/retry in place (after a short pause for an isolated hit, or after the site came
        back from an outage), False to give up and take the old fail path."""
        if not WAIT_FOR_SITE_UP:
            return False
        tag = f"[{self.account.get('loginUsername', '?')}]"
        if note_site_5xx(where, status):
            self._report("site_down_wait", f"{where} -> HTTP {status}", None)
            return await wait_for_site_up(f"{tag} {where}")
        pause = random.uniform(2.0, 4.0)
        logger.info(f"{tag} [SiteGate] isolated HTTP {status} on {where} — reloading in {pause:.1f}s")
        await asyncio.sleep(pause)
        return True

    async def _human_delay(self, min_s: float = 0.5, max_s: float = 2.0):
        """Sleep for a human-shaped interval.

        Uniform sampling (what this used to do) has a flat histogram and hard walls at both
        ends — over a few hundred requests that is itself a recognisable signature, since no
        human produces a rectangular distribution of pauses. Real inter-action gaps are
        right-skewed: mostly quick, occasionally much slower. Sample lognormal instead, with
        the median at the midpoint of the requested range.

        min_s/max_s are now a TYPICAL range rather than hard bounds: the floor is enforced
        (being too fast is the risk we are avoiding) but the upper tail is allowed to run
        past max_s, capped at 3x so a stray sample cannot stall a run.
        """
        median = max(min_s, (min_s + max_s) / 2.0)
        delay = random.lognormvariate(math.log(median), 0.35)
        await asyncio.sleep(min(max(delay, min_s), max_s * 3.0))

    async def _wait_url_left_formulario(self, page):
        """FIX (análise 2026-10-26): espera o submit sair da página Formulario
        (URL passa a apontar Schedule.jsp/ScheduleController) — usada como early-exit
        da espera dos confirm dialogs. Quando o site já navegou, segurar a espera dos
        dialogs é tempo morto."""
        try:
            for _ in range(16):  # teto ~8s, chamado por asyncio.wait(timeout=8.5)
                await asyncio.sleep(0.5)
                url = page.url
                if "Schedule" in url or "ScheduleController" in url:
                    return True
        except Exception:
            logger.debug('[silent] return True :: Exception')
        return False

    # =========================================================================
    # HAMMER + PAGE-LEVEL RECOVERY helpers (v4 fusion — portado do Code B)
    # =========================================================================
    def _hammer_backoff(self, attempt: int) -> float:
        """Exponential backoff with jitter for one hammer attempt (1-indexed)."""
        base = HAMMER_BACKOFF_BASE * (2 ** max(0, attempt - 1))
        jitter = base * HAMMER_BACKOFF_JITTER
        return max(0.2, base + random.uniform(-jitter, jitter))

    async def _hammer_async(self, coro_factory, *, label: str,
                            retries: Optional[int] = None):
        """Run an awaitable factory up to `retries` times until it returns a truthy result."""
        if not HAMMER_ENABLED:
            try:
                return await coro_factory()
            except Exception as exc:
                logger.warning(f"[Hammer:{label}] disabled, single attempt raised "
                               f"{type(exc).__name__}: {str(exc)[:120]}")
                return None
        n = retries if retries is not None else HAMMER_RETRIES
        last_exc = None
        for attempt in range(1, n + 1):
            try:
                result = await coro_factory()
                if result:
                    if attempt > 1:
                        logger.info(f"[Hammer:{label}] succeeded on attempt {attempt}/{n}")
                    return result
                logger.warning(f"[Hammer:{label}] attempt {attempt}/{n} returned falsy")
            except Exception as exc:
                last_exc = exc
                logger.warning(f"[Hammer:{label}] attempt {attempt}/{n} raised "
                                f"{type(exc).__name__}: {str(exc)[:120]}")
            if attempt < n:
                wait = self._hammer_backoff(attempt)
                logger.info(f"[Hammer:{label}] backing off {wait:.2f}s before retry")
                await asyncio.sleep(wait)
        if last_exc is not None:
            logger.error(f"[Hammer:{label}] exhausted {n} attempts — last error: "
                         f"{type(last_exc).__name__}: {str(last_exc)[:160]}")
        else:
            logger.error(f"[Hammer:{label}] exhausted {n} attempts — no exception, all returned falsy")
        return None

    async def _ajax_wait_for_next_question(self, page, qid: str) -> Optional[str]:
        """Wait up to HAMMER_NEXT_QUESTION_TIMEOUT for the page to expose either
        #btnContinue (chain done) or a NEW #cb_question_X select that wasn't
        answered yet. Returns the new question id, or '__DONE__' if the chain
        completed, or None on timeout (caller treats None as 'AJAX failed')."""
        try:
            before = set(await page.evaluate(
                """() => Array.from(document.querySelectorAll('select[id^="cb_question_"]'))
                           .map(el => el.id.replace('cb_question_',''))"""
            ))
        except Exception:
            before = set()
        try:
            # Check for NEW question FIRST (the common case for 6 of 7 questions)
            try:
                await page.wait_for_function(
                    """(before) => {
                        const now = Array.from(
                            document.querySelectorAll('select[id^="cb_question_"]')
                        ).map(el => el.id.replace('cb_question_',''));
                        return now.some(id => !before.includes(id));
                    }""",
                    arg=list(before),
                    timeout=int(HAMMER_NEXT_QUESTION_TIMEOUT * 1000),
                )
                after = await page.evaluate(
                    """() => Array.from(document.querySelectorAll('select[id^="cb_question_"]'))
                           .map(el => el.id.replace('cb_question_',''))"""
                )
                new_ones = [q for q in after if q not in before]
                return new_ones[0] if new_ones else None
            except PlaywrightError:
                pass

            # No new question — check if #btnContinue appeared (chain done)
            try:
                await page.wait_for_function(
                    "() => !!document.querySelector('#btnContinue') && "
                    "document.querySelector('#btnContinue').offsetParent !== null",
                    timeout=int(HAMMER_NEXT_QUESTION_TIMEOUT * 1000),
                )
                return "__DONE__"
            except PlaywrightError:
                return None
        except Exception as exc:
            logger.warning(f"[Hammer] _ajax_wait_for_next_question raised "
                           f"{type(exc).__name__}: {str(exc)[:120]}")
            return None

    async def _hammer_question_answer(self, page, qid: str, value: str) -> bool:
        """HAMMER-wrapped answer to one Questionario dropdown. select_option + verify the
        next question appeared + re-fire goNext() on stall, up to HAMMER_RETRIES times."""
        async def _attempt() -> bool:
            try:
                sel = page.locator(f"select#cb_question_{qid}").first
                if await sel.count() > 0:
                    current = await sel.evaluate("el => el.value")
                    if current != value:
                        await sel.select_option(value)
                        await asyncio.sleep(0.1)
            except Exception as exc:
                logger.warning(f"[Hammer:Q{qid}] select_option raised "
                               f"{type(exc).__name__}: {str(exc)[:120]}")
            nxt = await self._ajax_wait_for_next_question(page, qid)
            if nxt is not None:
                logger.info(f"[Hammer:Q{qid}] AJAX advanced -> "
                            f"{'DONE' if nxt == '__DONE__' else f'Q{nxt}'}")
                return True
            logger.warning(f"[Hammer:Q{qid}] AJAX stalled — re-firing goNext({qid}, {value!r})")
            try:
                await page.evaluate(
                    "(args) => { if (typeof window.goNext === 'function') "
                    "window.goNext(args[0], args[1]); }",
                    [qid, value],
                )
            except Exception as exc:
                logger.warning(f"[Hammer:Q{qid}] goNext evaluate raised "
                               f"{type(exc).__name__}: {str(exc)[:120]}")
                return False
            nxt = await self._ajax_wait_for_next_question(page, qid)
            if nxt is not None:
                logger.info(f"[Hammer:Q{qid}] goNext re-fire advanced -> "
                            f"{'DONE' if nxt == '__DONE__' else f'Q{nxt}'} (after re-fire)")
                return True
            return False
        result = await self._hammer_async(_attempt, label=f"Q{qid}={value}")
        return bool(result)

    async def _navigate_questionario(self, page, quest_url: str, *,
                                     attempt_label: str = "initial") -> bool:
        """Navigate (or reload) the Questionario page, retrying through a server down phase.
        Returns True on a clean load (form present), False if every reload attempt failed.
        A 5xx answer parks on the site-down gate and reloads WITHOUT using up a load attempt."""
        reload_attempt = 0
        site_parks = 0
        while reload_attempt < QUEST_RELOAD_RETRIES:
            reload_attempt += 1
            try:
                logger.info(f"[Step 4/5] Navigating to Questionario ({attempt_label}, "
                            f"load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES})")
                nav = await page.goto(quest_url, wait_until="domcontentloaded",
                                      timeout=int(QUEST_RELOAD_TIMEOUT * 1000))
                if (
                    nav is not None
                    and nav.status in SITE_DOWN_STATUSES
                    and site_parks < SITE_DOWN_MAX_PARKS_PER_STEP
                ):
                    site_parks += 1
                    if await self._wait_out_5xx("Questionario", nav.status):
                        reload_attempt -= 1  # the site was down — not this attempt's fault
                        continue
                has_form = await page.evaluate(
                    """() => !!(document.querySelector('select[id^="cb_question_"]')
                                || document.querySelector('#questForm')
                                || document.querySelector('#btnContinue'))"""
                )
                if has_form:
                    logger.info(f"[Step 4/5] Questionario page loaded and form present "
                                f"(load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES})")
                    return True
                # FIX (2026-11-26): confirmed live (logs/api_bot.log, norberta71988,
                # 13:39-13:40) — "no form found" here isn't always a server flap. When the
                # account already has a registered application, the site pops 'Este
                # requerente já tem um pedido registado...' and redirects to home instead
                # of the form, on EVERY single load. handle_dialog() already caught that and
                # set _existing_record_alert — reloading again can never produce a form in
                # this case, so stop immediately instead of burning the remaining retries
                # (each with a growing backoff) on something retrying will never fix.
                if getattr(self, "_existing_record_alert", False):
                    logger.info(
                        f"[Step 4/5] Existing-application alert fired — the form will never "
                        f"appear here, stopping reload retries early "
                        f"(load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES})"
                    )
                    return False
                logger.warning(f"[Step 4/5] Questionario page returned 200 but no form "
                               f"found (load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES}) "
                               f"— server may be serving an error/maintenance page")
            except PlaywrightError as exc:
                err_msg = str(exc)
                # STRESS: 'Execution context was destroyed' = bot-detection redirect.
                # 'Target page, context or browser has been closed' = browser crash.
                # Both are FATAL for this page context — skip ALL retries, fall back to HTTP.
                if ("Execution context was destroyed" in err_msg or
                        "Target page, context or browser has been closed" in err_msg or
                        "TargetClosedError" in type(exc).__name__):
                    logger.error(f"[Step 4/5] FATAL browser error — "
                                 f"{type(exc).__name__}: {err_msg.splitlines()[0][:120]}. "
                                 f"Skipping remaining retries, will fall back to HTTP.")
                    return False
                logger.warning(f"[Step 4/5] Questionario navigation failed "
                               f"(load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES}): "
                               f"{type(exc).__name__}: {err_msg.splitlines()[0][:140]}")
            except Exception as exc:
                err_msg = str(exc)
                if "Execution context was destroyed" in err_msg or "TargetClosedError" in type(exc).__name__:
                    logger.error(f"[Step 4/5] FATAL browser error — "
                                 f"{type(exc).__name__}: {err_msg[:120]}. "
                                 f"Skipping remaining retries, will fall back to HTTP.")
                    return False
                logger.warning(f"[Step 4/5] Questionario navigation raised "
                               f"(load attempt {reload_attempt}/{QUEST_RELOAD_RETRIES}): "
                               f"{type(exc).__name__}: {err_msg[:140]}")
            if reload_attempt < QUEST_RELOAD_RETRIES:
                wait = min(QUEST_PAGE_RETRY_BACKOFF_MAX,
                           QUEST_PAGE_RETRY_BACKOFF_BASE * (2 ** (reload_attempt - 1)))
                logger.info(f"[Step 4/5] Retrying page load in {wait:.0f}s "
                            f"(server may be in a down phase of the 50s/90s up-down cycle)")
                await asyncio.sleep(wait)
        return False

    async def _submit_questionario_direct(self, page, fields: Dict[str, str]) -> bool:
        """Send the Questionario's final form POST straight from the loaded Questionario
        page, skipping the 6-question AJAX chain. #btnContinue is a plain submit of questForm,
        so this is the same navigation POST from the same page, just without the dropdown
        round-trips. Returns True once the Formulario (#vistoForm) has rendered."""
        t0 = time.time()
        try:
            await page.evaluate(
                """(fields) => {
                    const f = document.questForm || document.getElementById('questForm');
                    // Only our fields are sent: drop the names of the half-built chain's
                    // controls, then post the known answers as hidden inputs.
                    for (const el of Array.from(f.querySelectorAll('[name]')))
                        el.removeAttribute('name');
                    for (const [k, v] of fields) {
                        const i = document.createElement('input');
                        i.type = 'hidden'; i.name = k; i.value = v;
                        f.appendChild(i);
                    }
                    document.getElementById('btnContinue').style.display = 'block';
                }""",
                list(fields.items()),
            )
            # Submit with a REAL click on the page's own button, not form.submit():
            # form.submit() skips the submit event, so bd.js never sees the navigation and
            # the getTables fingerprint beacon then stops firing for the rest of the session
            # (confirmed live 2026-11-28: 0 beacons on Formulario AND Schedule.jsp, which
            # leaves /slots answering the empty stub).
            async with page.expect_navigation(wait_until="domcontentloaded", timeout=45000):
                await page.locator("#btnContinue").first.click(timeout=15000)
            await page.wait_for_selector("#vistoForm", timeout=30000)
        except Exception as exc:
            logger.warning(
                f"[Step 4/5] Direct Questionario POST did not reach the Formulario "
                f"({type(exc).__name__}: {str(exc).splitlines()[0][:100] if str(exc) else ''}) "
                f"— falling back to answering the dropdowns"
            )
            return False
        logger.info(
            f"[Step 4/5] Questionario submitted directly (no dropdown chain) — "
            f"Formulario ready in {time.time() - t0:.1f}s"
        )
        return True

    async def _fill_questionnaire_in_page(self, page) -> Tuple[str, dict]:
        """Drive the Questionario dropdowns in-page with per-question HAMMER.
        Returns (status, info): 'done' | 'stalled' | 'unknown_question' | 'btncontinue_timeout'."""
        answer_for = {
            "21": self.country_of_residence,
            "2": "01", "3": "SCH", "22": "N", "5": "O", "6": "10",
            "16": "FAM_N", "17": "FAM_N",
        }
        answered: List[str] = []
        # FIX (2026-12-03): right after a reload (domcontentloaded) the page's own script has
        # not yet pre-filled + locked the nationality question (Q1) from the profile, so Q1
        # briefly looks like an open question we have no answer for -> 'unknown_question' and
        # NOTHING got answered (seen live: uilsdaht1706's 15-min keepalive reload left the
        # residence question empty). An unknown question now gets a few seconds to settle
        # (become disabled/hidden/answered by the page) before it is treated as real.
        unknown_waits = 0
        steps = 0
        while steps < 14:
            steps += 1
            if await page.locator("#btnContinue").first.is_visible():
                return "done", {"answered": answered}
            pending = await page.evaluate(
                """
                (done) => Array.from(document.querySelectorAll('select[id^="cb_question_"]'))
                    .filter(el => !el.disabled && el.offsetParent !== null)
                    .map(el => el.id.replace('cb_question_',''))
                    .filter(id => !done.includes(id))
                """,
                answered,
            )
            if not pending:
                await asyncio.sleep(1.5)
                continue
            qid = pending[0]
            value = answer_for.get(qid)
            if value is None and unknown_waits < 10:
                unknown_waits += 1
                steps -= 1  # settling time does not use up a question step
                await asyncio.sleep(1.0)
                continue
            if value is None:
                opts = await page.evaluate(
                    "(id) => Array.from(document.getElementById('cb_question_'+id).options)"
                    ".map(o => o.value + '=' + (o.text||'').trim().slice(0,40))", qid)
                logger.error(f"[Step 4/5] Unknown question Q{qid} for residence "
                             f"{self.country_of_residence} — options: {opts[:20]}")
                return "unknown_question", {"qid": qid}
            ok = await self._hammer_question_answer(page, qid, value)
            if not ok:
                logger.warning(f"[Step 4/5] HAMMER exhausted on Q{qid}={value} — "
                               f"the site's AJAX chain did not advance after {HAMMER_RETRIES} "
                               f"in-page retries. This is the 'erro AJAX' symptom under load; "
                               f"the page-level recovery loop will reload and restart.")
                return "stalled", {"qid": qid, "value": value, "answered": answered}
            answered.append(qid)
            logger.info(f"[Step 4/5] Questionario UI: Q{qid} = {value} (via hammer)")
            await self._human_delay(0.3, 0.8)
        btn_wait_s = max(30, int(HAMMER_NEXT_QUESTION_TIMEOUT * (HAMMER_RETRIES + 1)))
        try:
            await page.locator("#btnContinue").first.wait_for(
                state="visible", timeout=btn_wait_s * 1000)
            return "done", {"answered": answered}
        except Exception:
            logger.warning(f"[Step 4/5] #btnContinue never became visible after {btn_wait_s}s "
                           f"— the final AJAX that computes tipo_visto likely failed under load; "
                           f"the page-level recovery loop will reload and retry.")
            return "btncontinue_timeout", {"answered": answered}

    # =========================================================================
    # SESSION WARMING + KEEPALIVE (v4 fusion — portado do Code B)
    # =========================================================================
    def _seconds_until_open(self) -> float:
        """Seconds remaining until SLOT_OPEN_HOUR in the configured timezone.
        Returns <= 0 if the open time has already passed (caller proceeds immediately)."""
        try:
            tz = ZoneInfo(SLOT_OPEN_TZ)
        except Exception:
            tz = timezone.utc
        now_local = datetime.now(tz)
        target = now_local.replace(hour=SLOT_OPEN_HOUR, minute=SLOT_OPEN_MINUTE,
                                   second=0, microsecond=0)
        return (target - now_local).total_seconds()

    def _keepalive_url(self) -> str:
        """FIX (2026-10-28): retorna a URL para keepalive GETs, configurável via
        KEEPALIVE_PAGE env var. Isto é a página que os followers vão GET a cada
        ~120s para manter a sessão quente sem parecer polling de /slots.

        Opções (testar qual é mais segura contra o WAF):
        - 'schedule' (default): Schedule.jsp — mas pode parecer polling ao WAF
        - 'questionario': Questionario — mais discreto, não tem /slots
        - 'pedidos': Pedidos — ainda mais discreto, é a lista de pedidos do user
        - 'home': /VistosOnline/ — a home da área autenticada

        A ideia é que os followers (contas reais) fiquem nesta página durante
        o warming, SEM tocar em /slots. Só quando o scout sinaliza é que eles
        navegam para Schedule.jsp e fazem fire /slots + booking.
        """
        posto = getattr(self, "_posto_id", self.consular_post_id)
        page = KEEPALIVE_PAGE
        if page == "questionario":
            return f"{BASE_URL}/VistosOnline/Questionario"
        elif page == "pedidos":
            return f"{BASE_URL}/VistosOnline/Pedidos"
        elif page == "home":
            return f"{BASE_URL}/VistosOnline/"
        else:  # "schedule" (default)
            return f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={posto}"

    async def _keepalive_get(self, schedule_url: str,
                             watched_min: float = 0.0) -> bool:
        """Send a benign GET to keep the session alive (zero captchas).
        Returns True if the session is alive, False if it expired (redirect to login).
        The URL is configurable via KEEPALIVE_PAGE — see _keepalive_url()."""
        try:
            t0 = time.monotonic()
            resp = self.session.get(schedule_url, headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin", "Sec-Fetch-User": "?1",
                "Upgrade-Insecure-Requests": "1",
            })
            k_ms = (time.monotonic() - t0) * 1000
            if resp.status_code == 200 and _resp_session_lost(resp):
                logger.error(f"[Keepalive] Schedule.jsp -> 200 but the page says the session "
                             f"is lost ({watched_min:.1f} min watched) — session expired")
                self._session_dead = "keepalive-session-lost-page"
                return False
            if resp.status_code == 200:
                logger.debug(f"[Keepalive] Schedule.jsp -> 200 in {k_ms:.0f}ms "
                             f"(session alive, {watched_min:.1f} min watched)")
                # DIA-D P10: site respondeu → 'up'
                try:
                    if dia_d_kit:
                        dia_d_kit.set_site_cycle("up")
                except Exception:
                    pass
                return True
            if resp.status_code in (302, 303, 307):
                logger.error(f"[Keepalive] Schedule.jsp redirected — session expired")
                self._session_dead = "keepalive-redirected-to-login"
                # DIA-D P10: redirecionou para login → 'down' (sessão/site)
                try:
                    if dia_d_kit:
                        dia_d_kit.set_site_cycle("down")
                except Exception:
                    pass
                return False
            logger.debug(f"[Keepalive] Schedule.jsp -> HTTP {resp.status_code} "
                         f"(server flapping, session likely alive)")
            if resp.status_code in SITE_DOWN_STATUSES:
                # SiteGate (2026-12-02): count it; if the site is down, park here (no /slots
                # polling into an outage) until the probe sees it back.
                await self._wait_out_5xx("keepalive", resp.status_code)
            # DIA-D P10: respondeu algo fora do redirect → 'up' (flapping, mas vivo)
            try:
                if dia_d_kit:
                    dia_d_kit.set_site_cycle("up")
            except Exception:
                pass
            return True
        except TRANSPORT_ERRORS:
            logger.debug("[Keepalive] transport error (non-fatal, server flapping)")
            # DIA-D P10: transporte falhou → 'down' (site não respondeu)
            try:
                if dia_d_kit:
                    dia_d_kit.set_site_cycle("down")
            except Exception:
                pass
            return True
        except Exception:
            logger.debug("[Keepalive] unexpected error (non-fatal)")
            return True

    async def _warm_session_until_open(self) -> bool:
        """Hold the session alive with periodic benign GETs to Schedule.jsp until
        SLOT_OPEN_HOUR (Portugal time), then return True to let the caller proceed
        to real /slots polling."""
        seconds_left = self._seconds_until_open()
        if seconds_left <= 0:
            logger.info(f"[Warm] Current Portugal time is past {SLOT_OPEN_HOUR:02d}:"
                        f"{SLOT_OPEN_MINUTE:02d} — proceeding directly to /slots polling")
            return True

        username = self.account.get("loginUsername", "?")
        logger.info(f"[Warm] {username}: holding session warm for {seconds_left/60:.1f} min "
                    f"until {SLOT_OPEN_HOUR:02d}:{SLOT_OPEN_MINUTE:02d} {SLOT_OPEN_TZ} "
                    f"(warming every ~{SESSION_WARM_INTERVAL:.0f}s)")

        schedule_url = f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={self.consular_post_id}"
        warm_count = 0
        last_heartbeat_report = time.time()   

        while True:
            seconds_left = self._seconds_until_open()
            if seconds_left <= 0:
                logger.info(f"[Warm] {username}: reached {SLOT_OPEN_HOUR:02d}:"
                            f"{SLOT_OPEN_MINUTE:02d} {SLOT_OPEN_TZ} — exiting warm loop after "
                            f"{warm_count} warming GETs, transitioning to /slots polling")
                return True

            warm_count += 1
            try:
                t0 = time.monotonic()
                resp = self.session.get(
                    schedule_url,
                    headers={
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Sec-Fetch-Dest": "document",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Site": "same-origin",
                        "Sec-Fetch-User": "?1",
                        "Upgrade-Insecure-Requests": "1",
                    },
                )
                elapsed_ms = (time.monotonic() - t0) * 1000
                if resp.status_code == 200 and _resp_session_lost(resp):
                    logger.error(f"[Warm] {username}: GET #{warm_count} Schedule.jsp -> 200 but "
                                 f"the page says the session is lost — aborting warm loop")
                    self._session_dead = "warm-session-lost-page"
                    return False
                if resp.status_code == 200:
                    logger.info(f"[Warm] {username}: GET #{warm_count} Schedule.jsp -> "
                                f"200 in {elapsed_ms:.0f}ms "
                                f"({seconds_left/60:.1f} min until open)")
                else:
                    logger.warning(f"[Warm] {username}: GET #{warm_count} Schedule.jsp -> "
                                   f"HTTP {resp.status_code} "
                                   f"(session may be expiring or server flapping)")
                    if resp.status_code in (302, 303, 307):
                        logger.error(f"[Warm] {username}: Schedule.jsp redirected — "
                                     f"session expired during warming, aborting warm loop")
                        self._session_dead = "warm-redirected-to-login"
                        return False
                    if resp.status_code in SITE_DOWN_STATUSES:
                        # SiteGate (2026-12-02): count it / park while the site is down.
                        await self._wait_out_5xx("warm GET", resp.status_code)
            except TRANSPORT_ERRORS as exc:
                logger.warning(f"[Warm] {username}: GET #{warm_count} transport error "
                               f"({type(exc).__name__}: {str(exc)[:80]}) — session kept, "
                               f"will retry next interval")
            except Exception as exc:
                logger.warning(f"[Warm] {username}: GET #{warm_count} raised "
                               f"{type(exc).__name__}: {str(exc)[:100]}")

            if time.time() - last_heartbeat_report > 300:
                self._report("session_warming",
                             f"warm GET #{warm_count}, {seconds_left/60:.1f} min until open",
                             stage_for("slots_waiting"))
                last_heartbeat_report = time.time()

            interval = SESSION_WARM_INTERVAL + random.uniform(0, SESSION_WARM_JITTER)
            sleep_for = min(interval, max(1.0, seconds_left))
            await asyncio.sleep(sleep_for)

    # =========================================================================
    # FORM HOLD MODE (manter sessão pronta no Formulário)
    # =========================================================================
    def _record_form_hold_sample(
        self, elapsed_min: float, http_status: int, response_ms: int,
        session_alive: bool, notes: str = ""
    ):
        """FIX (2026-10-28): regista cada keepalive durante o form hold num CSV
        para análise de expiração do token/sessão. Depois de um run de 4h, o user
        pode ver exactamente QUANDO a sessão morreu (e indirectamente, quando o
        __RequestVerificationToken expirou).

        CSV: logs/formulario_hold.csv
        Colunas: timestamp_utc,timestamp_local,username,elapsed_min,keepalive_page,
                 http_status,response_ms,session_alive,notes
        """
        try:
            os.makedirs(os.path.dirname(FORM_HOLD_CSV), exist_ok=True)
            is_new = not os.path.exists(FORM_HOLD_CSV)
            now_utc = datetime.now(timezone.utc)
            now_local = now_utc.astimezone()
            with open(FORM_HOLD_CSV, "a", encoding="utf-8") as fh:
                if is_new:
                    fh.write(
                        "timestamp_utc,timestamp_local,username,elapsed_min,"
                        "keepalive_page,http_status,response_ms,session_alive,notes\n"
                    )
                fh.write(
                    f"{now_utc.isoformat(timespec='seconds')},"
                    f"{now_local.isoformat(timespec='seconds')},"
                    f"{self.account.get('loginUsername', '?')},"
                    f"{elapsed_min:.1f},"
                    f"{KEEPALIVE_PAGE},"
                    f"{http_status},"
                    f"{response_ms},"
                    f"{'alive' if session_alive else 'DEAD'},"
                    f"{notes[:120]}\n"
                )
        except Exception as e:
            logger.warning(f"[FormHold] Could not record hold sample: {e}")

    async def _quest_ready_for_continue(self, page):
        """(ok, why) — is the held page still the ANSWERED Questionário, ready for a direct
        #btnContinue click? Local DOM check only (no request). Every condition must hold:
        on the Questionário URL, session not lost, #btnContinue visible, at least one
        question present and every visible question answered."""
        try:
            url = page.url or ""
        except Exception:
            return False, "page unavailable"
        if "Questionario" not in url and "QuestNextQuestion" not in url:
            return False, f"not on the Questionário (url={url[:60]})"
        try:
            st = await page.evaluate("""() => {
                const sels = [...document.querySelectorAll('select[id^="cb_question_"]')]
                    .filter(s => s.offsetParent !== null);
                const btn = document.querySelector('#btnContinue');
                return {
                    html: document.documentElement ? document.documentElement.outerHTML : '',
                    visible: sels.length,
                    unanswered: sels.filter(s => !s.value).length,
                    btn: !!(btn && btn.offsetParent !== null && !btn.disabled),
                };
            }""")
        except Exception as exc:
            return False, f"page check failed ({type(exc).__name__})"
        if _is_session_lost_text(st.get("html", ""), url):
            return False, "session lost"
        if not st.get("btn"):
            return False, "#btnContinue not visible"
        if not st.get("visible"):
            return False, "no questions on the page"
        if st.get("unanswered"):
            return False, f"{st['unanswered']} question(s) unanswered"
        return True, f"{st['visible']} questions answered, #btnContinue visible"

    async def _hold_questionario_and_wait_for_signal(self, page) -> bool:
        """Hold a logged-in session on the (already filled) Questionário until slots are
        confirmed open, then return True — the caller reloads, refills and clicks
        #btnContinue -> Formulário -> Schedule.jsp -> /slots -> book. No captcha spent while
        holding.

        FIX (2026-12-02):
          - Wakes on the EXTERNAL signal backend (SIGNAL_STATUS_URL, polled every
            SIGNAL_POLL_INTERVAL_SECONDS) as well as an in-process scout — before, it only
            heard a scout in the same process, so a signal from another process / the
            extension / a manual START never woke it.
          - The dropdown refresh (session keepalive) was indented inside the "page is NOT on
            the Questionário" branch, so in the normal case it never ran. Now it runs every
            ~60s while the page is on the Questionário; the off-page branch only recovers.

        Returns False on timeout (FORM_HOLD_MAX_MINUTES) or a session that can't be
        recovered — the outer retry then rebuilds with a fresh login.
        """
        username = self.account.get("loginUsername", "?")
        started = time.time()
        deadline = (
            started + FORM_HOLD_MAX_MINUTES * 60
            if FORM_HOLD_MAX_MINUTES > 0
            else None
        )
        refill_count = 0
        last_heartbeat_report = time.time()
        refill_interval = 60.0
        next_refill = time.time() + random.uniform(refill_interval * 0.9, refill_interval * 1.15)
        next_reload = time.time() + QUEST_HOLD_RELOAD_MINUTES * 60
        reload_count = 0
        refill_repairs = 0
        site_parks = 0
        quest_url = f"{BASE_URL}/VistosOnline/Questionario"

        logger.info(
            f"[QuestHold] {username}: hold iniciado no Questionário — signal check a cada "
            f"{SIGNAL_POLL_INTERVAL_SECONDS:.0f}s ({SIGNAL_STATUS_URL}), re-preenche dropdowns "
            f"a cada ~{refill_interval:.0f}s"
            + (f", por até {FORM_HOLD_MAX_MINUTES:.0f} min" if deadline else " (sem limite)")
        )

        _init_sentinel()

        while True:
            elapsed_min = (time.time() - started) / 60

            if await _slots_signaled():
                logger.info(
                    f"[QuestHold] {username}: SIGNAL recebido após {elapsed_min:.1f} min "
                    f"({refill_count} re-fills) — a avançar para o Formulário!"
                )
                return True

            # In-process sentinel death (found=False + event set): just clear and keep holding.
            ev = _sentinel.get("event")
            if ev is not None and ev.is_set() and not _sentinel.get("found"):
                ev.clear()

            if deadline and time.time() >= deadline:
                logger.warning(
                    f"[QuestHold] {username}: timeout após {elapsed_min:.1f} min "
                    f"({refill_count} re-fills) — nenhum signal recebido"
                )
                return False

            # FIX (2026-12-02): REAL keepalive — reload the Questionário in the browser every
            # QUEST_HOLD_RELOAD_MINUTES (idle sessions die after 20-30 min; the dropdown
            # "change" events below are client-side and not proven to reach the server).
            if QUEST_HOLD_RELOAD_MINUTES > 0 and time.time() >= next_reload:
                next_reload = time.time() + QUEST_HOLD_RELOAD_MINUTES * 60
                reload_count += 1
                try:
                    resp = await page.goto(quest_url, wait_until="domcontentloaded",
                                           timeout=45000)
                    code = resp.status if resp else None
                    # SiteGate (2026-12-02): a 5xx here is the site shedding load, not a dead
                    # session — park (browser kept open) until the probe sees it back, then
                    # reload again right away instead of filling an error page.
                    if code in SITE_DOWN_STATUSES:
                        site_parks += 1
                        if (site_parks > SITE_DOWN_MAX_PARKS_PER_STEP
                                or not await self._wait_out_5xx("QuestHold reload", code)):
                            logger.error(f"[QuestHold] {username}: site still answering {code} "
                                         f"on the keepalive reload — giving up the hold")
                            return False
                        next_reload = time.time()  # reload again now that it is back
                        continue
                    site_parks = 0
                    body = ""
                    try:
                        body = await page.evaluate(
                            "() => document.documentElement ? document.documentElement.outerHTML : ''")
                    except Exception:
                        pass
                    if _is_session_lost_text(body, page.url):
                        logger.error(
                            f"[QuestHold] {username}: keepalive reload #{reload_count} — "
                            f"SESSION LOST after {elapsed_min:.1f} min (HTTP {code}, "
                            f"url={page.url[:80]})"
                        )
                        return False
                    status_fill, _info = await self._fill_questionnaire_in_page(page)
                    logger.info(
                        f"[QuestHold] {username}: keepalive reload #{reload_count} "
                        f"({elapsed_min:.1f} min) -> HTTP {code}, session alive, "
                        f"questionário re-preenchido={status_fill}"
                    )
                    if status_fill != "done":
                        # FIX (2026-12-03): a refill that didn't finish used to be left as is
                        # for the next 15 min (questions half answered, no #btnContinue —
                        # the shortcut was lost). Reload + refill again shortly.
                        refill_repairs += 1
                        if refill_repairs <= 5:
                            logger.warning(
                                f"[QuestHold] {username}: refill not complete "
                                f"({status_fill}) — reloading again in 20s "
                                f"(repair {refill_repairs}/5)"
                            )
                            next_reload = time.time() + 20
                        else:
                            logger.error(
                                f"[QuestHold] {username}: Questionário refill keeps failing "
                                f"({status_fill}) — giving up the hold (fresh login next)"
                            )
                            return False
                    else:
                        refill_repairs = 0
                    # the reload already counts as activity; push the light refresh back
                    next_refill = time.time() + random.uniform(
                        refill_interval * 0.9, refill_interval * 1.15)
                except Exception as exc:
                    if _is_proxy_death(exc):
                        note_proxy_blocked(self.proxy, exc)
                        # FIX (2026-12-03): the proxy died, not the session — move the
                        # session to another proxy and keep holding (no re-login).
                        new_page = await self._swap_proxy_keep_session(
                            "Questionário hold", quest_url)
                        if new_page is not None:
                            page = new_page
                            next_reload = time.time()  # refill on the new page right away
                            continue
                        if self._swap_fail in ("session-lost", "new-proxy-failed",
                                               "page-incomplete", "max-swaps"):
                            return False
                    logger.warning(
                        f"[QuestHold] {username}: keepalive reload #{reload_count} failed "
                        f"({type(exc).__name__}: {str(exc)[:80]}) — retrying in 60s"
                    )
                    note_proxy_blocked(self.proxy, exc)
                    next_reload = time.time() + 60

            if time.time() >= next_refill:
                next_refill = time.time() + random.uniform(
                    refill_interval * 0.9, refill_interval * 1.15)
                try:
                    page_url = page.url
                    if "Questionario" not in page_url and "QuestNextQuestion" not in page_url:
                        # Page left the Questionário (session lost / redirect) — recover in
                        # place: reload it and refill, no re-login, no captcha.
                        logger.warning(
                            f"[QuestHold] {username}: página fora do Questionário "
                            f"(URL={page_url[:80]}) após {elapsed_min:.1f} min — a recarregar"
                        )
                        try:
                            _rec = await page.goto(quest_url, wait_until="domcontentloaded",
                                                   timeout=30000)
                            _rec_code = _rec.status if _rec else None
                            if _rec_code in SITE_DOWN_STATUSES:
                                site_parks += 1
                                if (site_parks > SITE_DOWN_MAX_PARKS_PER_STEP
                                        or not await self._wait_out_5xx("QuestHold recovery",
                                                                        _rec_code)):
                                    logger.error(f"[QuestHold] {username}: site still "
                                                 f"answering {_rec_code} — giving up the hold")
                                    return False
                                next_refill = time.time()  # retry the recovery now
                                continue
                            has_form = await page.evaluate(
                                """() => !!(document.querySelector('select[id^="cb_question_"]')
                                    || document.querySelector('#questForm')
                                    || document.querySelector('#btnContinue'))"""
                            )
                            if not has_form:
                                logger.error(
                                    f"[QuestHold] {username}: Questionário não carregou após "
                                    f"recarga — sessão morta"
                                )
                                return False
                            status, _info = await self._fill_questionnaire_in_page(page)
                            logger.info(
                                f"[QuestHold] {username}: Questionário recarregado, "
                                f"re-preenchimento={status}"
                            )
                        except Exception as exc:
                            logger.error(
                                f"[QuestHold] {username}: falha ao recarregar Questionário: "
                                f"{type(exc).__name__}: {str(exc)[:80]}"
                            )
                            note_proxy_blocked(self.proxy, exc)
                            if _is_proxy_death(exc):
                                new_page = await self._swap_proxy_keep_session(
                                    "Questionário recovery", quest_url)
                                if new_page is not None:
                                    page = new_page
                                    next_reload = time.time()
                                    continue
                            return False
                    else:
                        # Normal case: keep the session active with client-side activity.
                        try:
                            await page.evaluate(
                                """
                                () => {
                                    const form = document.querySelector('#questForm') || document.body;
                                    const rect = form.getBoundingClientRect();
                                    const x = rect.left + Math.random() * rect.width;
                                    const y = rect.top + Math.random() * rect.height;
                                    form.dispatchEvent(new MouseEvent('mousemove', {view: window, bubbles: true, clientX: x - 2, clientY: y - 2}));
                                    setTimeout(() => form.dispatchEvent(new MouseEvent('mousemove', {view: window, bubbles: true, clientX: x, clientY: y})), 50 + Math.random() * 100);
                                }
                                """
                            )
                            await asyncio.sleep(random.uniform(0.3, 0.8))
                        except Exception:
                            pass
                        # READ-ONLY status (2026-12-02): do NOT dispatch change/input on the
                        # answered cb_question_ selects — on the real site that resets the
                        # following questions (answered drops to 1, #btnContinue disappears),
                        # which kills the post-signal SHORTCUT. The session itself is kept
                        # alive by the in-browser keepalive reload every QUEST_HOLD_RELOAD_MINUTES.
                        touch_result = await page.evaluate(
                            """
                            () => {
                                const selects = Array.from(document.querySelectorAll('select[id^="cb_question_"]'))
                                    .filter(s => s.offsetParent !== null);
                                // '-1' is the "Seleccione uma opção" placeholder, not an answer
                                const answered = selects.filter(s => s.value && s.value !== '-1').length;
                                const btn = document.querySelector('#btnContinue');
                                const btn_visible = !!(btn && btn.offsetParent !== null);
                                return `answered=${answered}/${selects.length}, btnContinue=${btn_visible}`;
                            }
                            """
                        )
                        if "btnContinue=false" in str(touch_result):
                            # FIX (2026-12-03): the answered state was lost (half-filled after
                            # a reload, or reset by the site) — repair now with a reload +
                            # refill instead of discovering it only when the signal arrives.
                            logger.warning(
                                f"[QuestHold] {username}: Questionário not complete "
                                f"({touch_result}) — reload + refill now"
                            )
                            next_reload = time.time()
                        refill_count += 1
                        logger.info(
                            f"[QuestHold] {username}: re-fill #{refill_count} — "
                            f"{touch_result} ({elapsed_min:.1f} min)"
                        )
                        try:
                            import dashboard as _dash
                            _dash.update_quest_hold_state(
                                self.account.get("id"),
                                keepalive_count=refill_count,
                                last_interaction=f"re-fill #{refill_count} ({elapsed_min:.1f}min)",
                                phase=0,
                                phase_detail=f"hold {elapsed_min:.1f}min, keepalive #{refill_count}",
                            )
                        except Exception:
                            pass
                except Exception as exc:
                    logger.debug(
                        f"[QuestHold] {username}: re-fill falhou "
                        f"({type(exc).__name__}: {str(exc)[:80]})"
                    )

            if time.time() - last_heartbeat_report > 300:
                self._report(
                    "quest_hold_heartbeat",
                    f"hold {elapsed_min:.0f} min, {refill_count} re-fills, waiting for signal",
                    stage_for("formulario"),
                )
                last_heartbeat_report = time.time()

            # Wait until the next backend check (an in-process scout find wakes us at once).
            try:
                await asyncio.wait_for(_sentinel["event"].wait(),
                                       timeout=SIGNAL_POLL_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
            except Exception:
                await asyncio.sleep(SIGNAL_POLL_INTERVAL_SECONDS)

    async def _hold_formulario_and_wait_for_signal(self, page, context) -> bool:
        """FIX (2026-10-28): mantém a sessão pronta no Formulário (preenchido,
        1 submit de distância do calendário). Faz keepalive GETs a
        KEEPALIVE_PAGE para manter a sessão (e o __RequestVerificationToken)
        vivo. Quando _sentinel sinaliza vagas → return True (caller submete).

        Retorna:
        - True: signal recebido, sessão viva → submeter formulário
        - False: sessão morreu OU timeout FORM_HOLD_MAX_MINUTES → abortar

        CSV em logs/formulario_hold.csv regista cada keepalive para análise
        de expiração do token/sessão. Depois de um run, o user pode ver:
        - Quanto tempo a sessão durou antes de morrer
        - Que página de keepalive é mais segura (menos 403s)
        - Se o __RequestVerificationToken expira antes da sessão
        """
        username = self.account.get("loginUsername", "?")
        started = time.time()
        deadline = (
            started + FORM_HOLD_MAX_MINUTES * 60
            if FORM_HOLD_MAX_MINUTES > 0
            else None
        )
        keepalive_url = self._keepalive_url()
        poll_count = 0
        last_heartbeat_report = time.time()

        logger.info(
            f"[FormHold] {username}: hold iniciado — keepalive a "
            f"'{keepalive_url.split('/VistosOnline')[-1]}' a cada "
            f"{FORM_KEEPALIVE_INTERVAL:.0f}s"
            + (f" por até {FORM_HOLD_MAX_MINUTES:.0f} min" if deadline else " (sem limite)")
            + f"; samples -> {os.path.relpath(FORM_HOLD_CSV, WORKING_DIR)}"
        )

        _init_sentinel()
        my_gen = _sentinel.get("generation", 0)

        while True:
            poll_count += 1
            elapsed_min = (time.time() - started) / 60

            # Check timeout
            if deadline and time.time() >= deadline:
                logger.warning(
                    f"[FormHold] {username}: timeout após {elapsed_min:.1f} min "
                    f"({poll_count} keepalives) — nenhum signal recebido"
                )
                self._record_form_hold_sample(
                    elapsed_min, 0, 0, False, "timeout — no signal"
                )
                return False

            # Check if signal already arrived (non-blocking)
            if _sentinel.get("event") is not None and _sentinel["event"].is_set():
                if _sentinel.get("found"):
                    logger.info(
                        f"[FormHold] {username}: SIGNAL recebido no poll #{poll_count} "
                        f"após {elapsed_min:.1f} min — sessão viva, submetendo!"
                    )
                    self._record_form_hold_sample(
                        elapsed_min, 200, 0, True, "signal received — submitting"
                    )
                    return True
                else:
                    # Sentinel died — check if we should re-elect
                    if _sentinel.get("generation", 0) > my_gen:
                        my_gen = _sentinel["generation"]
                        logger.info(
                            f"[FormHold] {username}: sentinel morreu, nova geração "
                            f"{my_gen} — continuando hold"
                        )
                    # Clear the event so we wait for the new signal
                    _sentinel["event"].clear()

            # Send keepalive GET
            t0 = time.monotonic()
            try:
                resp = self.session.get(keepalive_url, headers={
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-User": "?1",
                    "Upgrade-Insecure-Requests": "1",
                })
                response_ms = int((time.monotonic() - t0) * 1000)
                http_status = resp.status_code

                if http_status == 200 and _resp_session_lost(resp):
                    logger.error(
                        f"[FormHold] {username}: keepalive #{poll_count} -> 200 but the page "
                        f"says the session is lost, após {elapsed_min:.1f} min — SESSÃO MORREU"
                    )
                    self._record_form_hold_sample(
                        elapsed_min, http_status, response_ms, False,
                        f"session-lost page after {elapsed_min:.1f} min"
                    )
                    return False
                if http_status == 200:
                    # Session alive, token should be valid
                    logger.info(
                        f"[FormHold] {username}: keepalive #{poll_count} "
                        f"'{KEEPALIVE_PAGE}' -> {http_status} in {response_ms}ms "
                        f"({elapsed_min:.1f} min, session ALIVE)"
                    )
                    self._record_form_hold_sample(
                        elapsed_min, http_status, response_ms, True
                    )
                elif http_status in (302, 303, 307):
                    # Session expired — redirected to login
                    logger.error(
                        f"[FormHold] {username}: keepalive #{poll_count} "
                        f"-> {http_status} (REDIRECT) após {elapsed_min:.1f} min — "
                        f"SESSÃO MORREU (token provavelmente expirou)"
                    )
                    self._record_form_hold_sample(
                        elapsed_min, http_status, response_ms, False,
                        f"redirect — session expired after {elapsed_min:.1f} min"
                    )
                    return False
                else:
                    logger.warning(
                        f"[FormHold] {username}: keepalive #{poll_count} "
                        f"-> {http_status} (server flapping?) após {elapsed_min:.1f} min"
                    )
                    self._record_form_hold_sample(
                        elapsed_min, http_status, response_ms, True,
                        f"unusual status {http_status}"
                    )
                    # Don't abort — might be transient
            except TRANSPORT_ERRORS as exc:
                response_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    f"[FormHold] {username}: keepalive #{poll_count} transport error "
                    f"({type(exc).__name__}) — session kept, will retry"
                )
                self._record_form_hold_sample(
                    elapsed_min, 0, response_ms, True,
                    f"transport error: {type(exc).__name__}"
                )
            except Exception as exc:
                response_ms = int((time.monotonic() - t0) * 1000)
                logger.warning(
                    f"[FormHold] {username}: keepalive #{poll_count} error: "
                    f"{type(exc).__name__}: {str(exc)[:80]}"
                )
                self._record_form_hold_sample(
                    elapsed_min, 0, response_ms, True,
                    f"error: {type(exc).__name__}"
                )

            # FIX (2026-10-28): TOCAR O FORMULÁRIO NO BROWSER a cada ~9 min (3 keepalives).
            # O user descobriu que keepalive GETs via HTTP NÃO mantêm o
            # __RequestVerificationToken vivo — a página mostra "Perdeu a sessão"
            # mesmo com 200s nos keepalives. A solução é tocar os campos do form
            # no browser para disparar eventos client-side que renovam o token.
            if poll_count % 3 == 0:
                try:
                    # Verificar se a página ainda está no Formulário (não navegou nem morreu)
                    page_url = page.url
                    if "Formulario" in page_url or "ScheduleController" in page_url:
                        # Dispatch change events em todos os campos do form
                        # para manter o token activo
                        touch_result = await page.evaluate(
                            """
                            () => {
                                const form = document.querySelector('#vistoForm');
                                if (!form) return 'no-form';
                                let touched = 0;
                                form.querySelectorAll('input, select, textarea').forEach(el => {
                                    if (el.name && el.value && !el.readOnly && !el.disabled) {
                                        el.dispatchEvent(new Event('input', {bubbles: true}));
                                        el.dispatchEvent(new Event('change', {bubbles: true}));
                                        touched++;
                                    }
                                });
                                // Também verificar se o token CSRF ainda está lá
                                const token = form.querySelector('[name="__RequestVerificationToken"]');
                                const token_val = token ? token.value.substring(0, 10) + '...' : 'NOT FOUND';
                                return `touched=${touched}, token=${token_val}`;
                            }
                            """
                        )
                        logger.info(
                            f"[FormHold] {username}: form touch #{poll_count // 3} — "
                            f"{touch_result} ({elapsed_min:.1f} min)"
                        )
                    else:
                        # A página saiu do Formulário — pode ter perdido a sessão
                        page_content = ""
                        try:
                            page_content = (await page.content())[:500].lower()
                        except Exception:
                            pass
                        if "perdeu a sess" in page_content or "session lost" in page_content:
                            logger.error(
                                f"[FormHold] {username}: PÁGINA MOSTRA 'Perdeu a sessão' "
                                f"após {elapsed_min:.1f} min — token expirou!"
                            )
                            self._record_form_hold_sample(
                                elapsed_min, 200, 0, False,
                                f"SESSION LOST — token expired after {elapsed_min:.1f} min"
                            )
                            return False
                        else:
                            logger.warning(
                                f"[FormHold] {username}: página não está no Formulário "
                                f"(URL={page_url[:80]}) — pode ter perdido sessão"
                            )
                except Exception as exc:
                    logger.debug(
                        f"[FormHold] {username}: form touch falhou "
                        f"({type(exc).__name__}: {str(exc)[:80]})"
                    )

            # Heartbeat to dashboard every 5 min
            if time.time() - last_heartbeat_report > 300:
                self._report(
                    "form_hold_heartbeat",
                    f"hold #{poll_count}, {elapsed_min:.0f} min, "
                    f"session alive, waiting for signal",
                    stage_for("formulario"),
                )
                last_heartbeat_report = time.time()

            # Sleep until next keepalive, but wake up to check signal
            try:
                await asyncio.wait_for(
                    _sentinel["event"].wait(),
                    timeout=FORM_KEEPALIVE_INTERVAL,
                )
                # Signal arrived during sleep — loop will handle it
            except asyncio.TimeoutError:
                pass  # Normal — just time for next keepalive
            except Exception:
                # _sentinel['event'] might be None if SENTINEL_MODE is off
                await asyncio.sleep(FORM_KEEPALIVE_INTERVAL)

    # =========================================================================
    # LOGIN COMUM (Donut + Híbrido) — extraído da duplicação de 2026-10-27
    # =========================================================================
    # O _login_via_donut e o step_hybrid_login tinham ~250 linhas com a MESMA
    # sequência (injeção de token -> submit -> fetch in-page -> confirmação ->
    # dump de falha -> sync de cookies), mas em versões diferentes — o donut
    # parava no click/Enter e o híbrido já tinha o requestSubmit + o fetch
    # in-page determinístico. Consertar um não consertava o outro. Agora os
    # dois chamam isto; tag parametriza os logs ('[Donut]'/'[Hybrid]').
    # =========================================================================
    async def _login_submit_and_confirm(
        self,
        page,
        context,
        captcha_token: str,
        widget_token: Optional[str],
        tag: str = "[Hybrid]",
        username_for_dump: str = "?",
        dialog_state: Optional[dict] = None,
        reprime=None,
        username: Optional[str] = None,
        password: Optional[str] = None,
    ) -> bool:
        """Injeção de token -> fetch in-page (ÚNICO) -> confirmação.

        reprime (2026-11-26): optional async callback `reprime(round_no) -> token|None`.
        When present, a retry round REFRESHES the browser (reload -> re-prime bd beacon ->
        re-fill credentials -> fresh IP-bound captcha token) instead of re-POSTing a new
        token on the stale page. This reproduces the manual winning flow a human confirmed
        on 2026-11-26: same account hit the generic "erro", pressed refresh, and the second
        attempt logged in. When reprime is None (e.g. the Donut path) the old same-page
        re-solve is kept.

        Retorna True quando a sessão está autenticada e self.session está
        populado com os cookies do browser. False em qualquer recusa.

        FIX (2026-10-28): dois bugs críticos corrigidos aqui:
        1. NÃO regista mais handler de diálogo — o caller (step_hybrid_login
           ou _login_via_donut) já o registou ANTES da navegação, para apanhar
           o banner de cookies E os alertas durante o preenchimento. Registar
           aqui outro causava 'Dialog.accept: Cannot accept dialog which is
           already handled!' — ambos disparavam dialog.accept(), o 2º falhava.
           O estado partilhado (dialog_state, dict com 'last_msg') é passado
           pelo caller; aqui só LEMOS.
        2. NÃO faz mais click/requestSubmit/Enter antes do fetch in-page. Esse
           click disparava o handler jQuery que fazia POST /login, e depois o
           fetch in-page abaixo fazia OUTRO POST /login com o MESMO token
           reCAPTCHA (single-use) — o 2º POST falhava com 'Foi encontrado um
           erro ao executar a operação.' em todos os runs. Agora só há UM POST,
           o fetch in-page determinístico (comprovado 3x pelo desenvolvedor
           anterior). O fetch inclui FormData(form) + captchaResponse=tok,
           logo tem tudo o que o site precisa sem precisar do handler jQuery.
        """
        # Estado partilhado com o handler de diálogo registado pelo caller.
        # Se ninguém passou (caminho antigo), criamos um dict vazio — o handler
        # que existe na página continuará a atualizá-lo, e nós só LEMOS.
        if dialog_state is None:
            dialog_state = {"last_msg": None}

        # ---- injeção do token no grecaptcha (reutilizável: 1ª tentativa E nos retries) ----
        # Extraído para uma função para que, após um refresh (reprime) numa ronda de retry,
        # o override do getResponse seja RE-aplicado na nova página (o contexto JS é novo).
        async def _inject_token(token):
            try:
                await page.wait_for_function(
                    "() => window.grecaptcha && window.grecaptcha.enterprise",
                    timeout=8000,
                )
            except Exception:
                logger.warning(
                    f"{tag} grecaptcha.enterprise never appeared before injection"
                )
            await page.evaluate(
                """
            (token) => {
                if (!window.grecaptcha) window.grecaptcha = {};
                const oR = () => token;
                window.grecaptcha.getResponse = oR;
                if (window.grecaptcha.enterprise) window.grecaptcha.enterprise.getResponse = oR;
                else window.grecaptcha.enterprise = { getResponse: oR };
                let t = document.querySelector('textarea[name="g-recaptcha-response"]');
                if (!t) {
                    t = document.createElement('textarea');
                    t.name = 'g-recaptcha-response';
                    t.style.display = 'none';
                    document.forms[0] && document.forms[0].appendChild(t);
                }
                if (t) t.value = token;
                try {
                    if (typeof ___grecaptcha_cfg !== 'undefined') {
                        const clients = ___grecaptcha_cfg.clients;
                        Object.keys(clients).forEach(k => {
                            const client = clients[k];
                            Object.keys(client).forEach(p => {
                                if (client[p] && typeof client[p] === 'object') {
                                    Object.keys(client[p]).forEach(pp => {
                                        if (client[p][pp] && typeof client[p][pp] === 'object') {
                                            Object.keys(client[p][pp]).forEach(ppp => {
                                                if (client[p][pp][ppp] && typeof client[p][pp][ppp].callback === 'function') {
                                                    client[p][pp][ppp].callback(token);
                                                }
                                            });
                                        }
                                    });
                                }
                            });
                        });
                    }
                } catch (e) {}
            }
            """,
                token,
            )

        # ---- injeção do token no grecaptcha (pulada quando o widget a emitiu) ----
        if widget_token:
            logger.info(f"{tag} Using the widget's own token — skipping injection")
        else:
            await _inject_token(captcha_token)
        await self._human_delay(1.0, 2.0)

        # ---- verificação do override (o site lê getResponse no submit) ----
        verified_len = (
            -1
            if widget_token
            else await page.evaluate(
                "() => (window.grecaptcha && window.grecaptcha.enterprise && "
                "window.grecaptcha.enterprise.getResponse) ? "
                "String(window.grecaptcha.enterprise.getResponse() || '').length : -1"
            )
        )
        logger.info(
            f"{tag} grecaptcha.getResponse() verified length: {verified_len} "
            f"(token was {len(captcha_token)})"
        )
        if not widget_token and verified_len != len(captcha_token):
            logger.warning(f"{tag} Override did not stick — re-injecting")
            await page.evaluate(
                "(token) => { window.grecaptcha.enterprise.getResponse = () => token; }",
                captcha_token,
            )

        # ---- captura da resposta do POST /login (status + body) ----
        login_status = {}

        async def _log_login_resp(resp):
            try:
                # SUCCESS SIGNAL (2026-11-26): the real human HAR capture showed the winning
                # pattern is POST /login -> 200, immediately followed by the PAGE's own GET to
                # Authentication.jsp coming back as a 302 REDIRECT (bouncing into the logged-in
                # account area) — that 302 is what a real success looks like on the wire, more
                # reliable/faster than scanning rendered page content. Watch for it on ANY
                # response (not just the POST) so it's caught the instant it happens.
                if (
                    resp.status in (301, 302, 303, 307, 308)
                    and "pedidodevistos.mne.gov.pt" in resp.url
                ):
                    login_status["redirect_seen"] = True
                    login_status["redirect_from"] = resp.url
                    try:
                        login_status["redirect_to"] = resp.headers.get("location", "")
                    except Exception:
                        pass
                    logger.info(
                        f"{tag} Redirect {resp.status} seen on {resp.url} -> "
                        f"{login_status.get('redirect_to', '?')} — treating as login success"
                    )
                if "/VistosOnline/login" not in resp.url:
                    return
                if resp.request.method != "POST":
                    return
                login_status["status"] = resp.status
                body = ""
                try:
                    body = (await resp.text())[:300]
                except Exception:
                    body = "<unreadable>"
                login_status["body"] = body
                logger.info(f"{tag} POST /login -> HTTP {resp.status} body={body!r}")
                # FIX (2026-10-28): marcar evidência de bloqueio do WAF/site
                # (403 no POST /login). Assim _hybrid_failed_accounts só
                # marca a conta quando há bloqueio real, não em falhas de
                # transporte/proxy ou bugs de submit.
                if resp.status == 403:
                    self._hybrid_block_evidence = True
                if resp.status != 200:
                    try:
                        d = os.path.join(WORKING_DIR, "debug_html")
                        os.makedirs(d, exist_ok=True)
                        p = os.path.join(
                            d, f"login_{resp.status}_{username_for_dump}_{int(time.time())}.html"
                        )
                        with open(p, "w", encoding="utf-8") as fh:
                            fh.write(body)
                    except Exception:
                        logger.debug('[silent] fh.write(body) :: Exception')
            except Exception:
                logger.debug('[silent] pass :: Exception')

        page.on("response", _log_login_resp)
        # Kept so the login page can be handed to the Formulario leg without this listener
        # still logging every later 302 as a "login success".
        self._login_resp_listener = _log_login_resp

        # ---- submit via REAL button click (bd.js re-challenges a hand-rolled fetch) ----
        # FIX (2026-11-24): a página passa o BotDetectorLib no load, mas um fetch('/login')
        # INJETADO é um pedido separado que o detector volta a desafiar — devolveu a página
        # /ch/bd.js no run 10. A correção é deixar o PRÓPRIO handler do site submeter: injeta-se
        # o token reCAPTCHA no form (textarea g-recaptcha-response + grecaptcha.getResponse) e
        # CLICA-SE no botão real "Iniciar Sessão". O POST sai então pelo fluxo instrumentado
        # por bd.js, que leva a assinatura que o servidor espera. Só há UM POST (o do site),
        # por isso o problema antigo do duplo-POST/token single-use (motivo do fetch) não se
        # aplica: já não fazemos fetch nenhum. A confirmação é feita pelo loop abaixo.
        logged_in = False

        # The page's real login path (confirmed from the dumped page 2026-11-24):
        #   $("#NewloginForm-d").submit(fn) [jQuery-bound] -> fn reads
        #   grecaptcha.enterprise.getResponse(); if non-empty -> doLogin(this)
        #   -> $.ajax POST /VistosOnline/login with {username,password,language,rgpd,captchaResponse}.
        # The form's inline onsubmit is only `event.preventDefault()`; the REAL handler is the
        # jQuery .submit() binding. #loginFormSubmitButton is disabled until the reCAPTCHA widget
        # callback fires, so we (a) inject the token into getResponse(), (b) enable the button,
        # (c) trigger the submit so the POST leaves via the site's own $.ajax (wrapped by bd.js).
        #
        # FIX (2026-11-25): triggering the login THROUGH the page's event machinery is
        # inherently flaky. bd.js deletes window.jQuery after setup (jquery=False is normal),
        # and a synthetic submit event reaches jQuery's bound .submit() handler for some
        # sessions but silently no-ops for others; requestSubmit()/button.click() additionally
        # run form validation that can quietly abort before the POST. Net effect: some accounts
        # POST (server answers), others log "no-response-seen" with no POST at all.
        #
        # Deterministic fix: replicate doLogin()'s exact request as a direct XHR from the page.
        # From the page dump, doLogin does `$.ajax({url:'/VistosOnline/login', type:'POST',
        # data:{username,password,language:'PT',rgpd:'Y',captchaResponse:getResponse()}})` — i.e.
        # a urlencoded XHR with X-Requested-With: XMLHttpRequest. We send that same XHR. $.ajax
        # IS an XHR, and accounts that reached the server already proved the page's XHR carries
        # bd.js's signature and is NOT re-challenged, so this is the legitimate login flow, just
        # triggered reliably. Strategy 'events' keeps the old trigger-chain as a fallback.
        _SUBMIT_JS = """
            (args) => {
                const tok = args.tok, strategy = args.strategy;
                const out = {attempts: []};
                try {
                    if (window.grecaptcha) {
                        if (!window.grecaptcha.enterprise) window.grecaptcha.enterprise = {};
                        window.grecaptcha.enterprise.getResponse = () => tok;
                        window.grecaptcha.getResponse = () => tok;
                    }
                } catch (e) {}
                const ta = document.getElementById('g-recaptcha-response');
                if (ta) ta.value = tok;
                let form = document.querySelector('#NewloginForm-d');
                if (!form) {
                    const u = document.querySelector("input[name='username']");
                    form = u ? u.closest('form') : null;
                }
                out.formId = form ? (form.id || '(no-id)') : null;
                out.jquery = !!window.jQuery;
                if (!form) return out;
                const btn = form.querySelector(
                    "#loginFormSubmitButton, button[type='submit'], input[type='submit']"
                );
                if (btn) { try { btn.disabled = false; btn.removeAttribute('disabled'); } catch (e) {} }

                // Self-heal: a long human-paced wait (MANUAL_CAPTCHA) can outlast whatever
                // cleared these fields after they were filled; re-set them from the known-good
                // credentials right before reading, so a stale/empty field never silently
                // submits a blank login. Dispatches input/change so any bound JS listener sees it.
                const uField = form.querySelector("input[name='username']");
                const pField = form.querySelector("input[name='password']");
                if (uField && !uField.value && args.fbUser) {
                    uField.value = args.fbUser;
                    uField.dispatchEvent(new Event('input', {bubbles: true}));
                    uField.dispatchEvent(new Event('change', {bubbles: true}));
                    out.userRefilled = true;
                }
                if (pField && !pField.value && args.fbPw) {
                    pField.value = args.fbPw;
                    pField.dispatchEvent(new Event('input', {bubbles: true}));
                    pField.dispatchEvent(new Event('change', {bubbles: true}));
                    out.pwRefilled = true;
                }
                const uVal = (uField || {}).value || '';
                const pVal = (pField || {}).value || '';
                out.user = uVal;
                out.hasPw = !!pVal;
                out.tokLen = (tok || '').length;

                const sendXhr = () => {
                    try {
                        const body = 'username=' + encodeURIComponent(uVal)
                            + '&password=' + encodeURIComponent(pVal)
                            + '&language=PT&rgpd=Y'
                            + '&captchaResponse=' + encodeURIComponent(tok || '');
                        const xhr = new XMLHttpRequest();
                        xhr.open('POST', '/VistosOnline/login', true);
                        xhr.setRequestHeader('Content-Type',
                            'application/x-www-form-urlencoded; charset=UTF-8');
                        xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
                        xhr.send(body);
                        out.attempts.push('xhr');
                        return true;
                    } catch (e) { out.xhrErr = String(e); return false; }
                };
                const tryJq = () => {
                    if (!window.jQuery) return false;
                    try { window.jQuery(form).trigger('submit'); out.attempts.push('jquery'); return true; }
                    catch (e) { out.jqErr = String(e); return false; }
                };
                const tryRequestSubmit = () => {
                    if (typeof form.requestSubmit !== 'function') return false;
                    try { form.noValidate = true; form.requestSubmit(btn || undefined);
                        out.attempts.push('requestSubmit'); return true; }
                    catch (e) { out.rsErr = String(e); return false; }
                };
                const tryDispatch = () => {
                    try {
                        form.dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));
                        out.attempts.push('dispatch'); return true;
                    } catch (e) { out.dispErr = String(e); return false; }
                };
                let order;
                if (strategy === 'events') order = [tryJq, tryRequestSubmit, tryDispatch];
                else if (strategy === 'prep') order = [];  // inject token + enable button only; caller clicks
                else order = [sendXhr];  // legacy fallback: deterministic direct XHR
                for (const fn of order) { if (fn()) { out.fired = true; break; } }
                return out;
            }
        """

        async def _do_submit(strategy="auto"):
            try:
                _args_base = {
                    "tok": captcha_token,
                    "fbUser": username or "",
                    "fbPw": password or "",
                }
                if strategy == "events":
                    # explicit fallback: fire the in-page event chain (jQuery/requestSubmit/dispatch)
                    info = await page.evaluate(
                        _SUBMIT_JS, {**_args_base, "strategy": "events"}
                    )
                    attempts = list(info.get("attempts") or [])
                else:
                    # DEFAULT: prep the form in-page (re-assert token override, fill the hidden
                    # g-recaptcha-response, enable the disabled-until-captcha button) and then fire a
                    # REAL, trusted Playwright click on the login button. The click produces a native
                    # submit event -> the site's jQuery .submit() handler -> doLogin() -> $.ajax POST
                    # (wrapped by bd.js), exactly how a human triggers it. (2026-11-26: replaced the
                    # injected XHR, which bypassed doLogin and the AjaxFailed() alert path.)
                    info = await page.evaluate(
                        _SUBMIT_JS, {**_args_base, "strategy": "prep"}
                    )
                    attempts = list(info.get("attempts") or [])
                    if info.get("userRefilled") or info.get("pwRefilled"):
                        logger.warning(
                            f"{tag} Credential field(s) were empty at submit time — "
                            f"self-healed from known creds (userRefilled="
                            f"{info.get('userRefilled', False)}, pwRefilled="
                            f"{info.get('pwRefilled', False)})"
                        )
                    clicked = False
                    for sel in (
                        "#loginFormSubmitButton",
                        "#NewloginForm-d button[type='submit']",
                        "#NewloginForm-d input[type='submit']",
                        "button[type='submit']",
                        "input[type='submit']",
                    ):
                        try:
                            btn = page.locator(sel).first
                            if await btn.count() > 0:
                                await btn.click(timeout=5000, force=True)
                                attempts.append(f"click:{sel}")
                                clicked = True
                                break
                        except Exception:
                            continue
                    if not clicked:
                        # the real button could not be clicked — fall back to the event chain
                        logger.warning(
                            f"{tag} Login button not clickable — falling back to event triggers"
                        )
                        info2 = await page.evaluate(
                            _SUBMIT_JS, {**_args_base, "strategy": "events"}
                        )
                        attempts += list(info2.get("attempts") or [])
                info["attempts"] = attempts
                logger.info(
                    f"{tag} Submit fired via {attempts} "
                    f"(user={info.get('user')!r}, hasPw={info.get('hasPw')}, "
                    f"tokLen={info.get('tokLen')}, jquery={info.get('jquery')})"
                )
                return info
            except Exception as exc:
                logger.warning(
                    f"{tag} submit eval failed: {type(exc).__name__}: {str(exc)[:120]}"
                )
                return {}

        logger.info(f"{tag} Submitting login (real button click -> doLogin)...")
        self._report("login_submitted", None, stage_for("login"))

        # The direct XHR we fire does NOT go through the site's AjaxFailed() -> alert() path,
        # so a score/captcha reject arrives as the POST RESPONSE BODY ({"type":"error"} / a
        # "Foi encontrado um erro" description), not as a browser alert(). Detect it from the
        # body so the refresh-retry actually triggers. (2026-11-26: without this the loop saw
        # HTTP 200 + no alert and treated it as neither reject nor no-POST, so it never retried.)
        def _is_reject_body(b):
            if not b:
                return False
            bl = "".join(str(b).lower().split())  # strip all whitespace
            return (
                '"type":"error"' in bl
                or '"type":"recaptchaerror"' in bl
                or "foiencontradoumerro" in bl
            )

        def _is_bd_challenge(b):
            # The POST was re-challenged by the bot-wall: body is the /ch/bd.js loader page,
            # not the app's JSON. A fresh token can't fix this — it's an IP/session block.
            if not b:
                return False
            bl = str(b).lower()
            return "/ch/bd.js" in bl or "botdetectorlib" in bl

        # ---- RETRY LOOP (2026-11-25) ----
        # A low reCAPTCHA-Enterprise score makes the server answer an otherwise-valid login
        # with a generic {"type":"error"} ("Foi encontrado um erro ao executar a operação").
        # Scores vary per token, so on that reject — or a silent no-POST — we re-solve a FRESH
        # token and re-submit on the SAME page (NO re-navigation, which is what keeps dying on
        # flaky proxy reloads). Rounds configurable via LOGIN_CAPTCHA_RETRIES (default 4).
        # NOTE: _do_submit's JS injects `captcha_token` (getResponse override + the XHR body)
        # at call time, so reassigning captcha_token below is enough — the fresh token is sent.
        _LOGIN_ROUNDS = max(1, int(os.environ.get("LOGIN_CAPTCHA_RETRIES", "4")))

        # A 5xx on the POST means the SITE was down, not that the token scored low: park until
        # it is back and redo the SAME round (reload -> fresh token), without spending one of
        # the _LOGIN_ROUNDS captcha retries on an attempt the server never evaluated.
        _round = 0
        _site_parks = 0
        _redo_round = False
        while True:
            if not _redo_round:
                _round += 1
                if _round > _LOGIN_ROUNDS:
                    break
            _reload_first = _round > 1 or _redo_round
            _redo_round = False
            if _reload_first:
                login_status.clear()
                dialog_state["last_msg"] = None
                if reprime is not None:
                    # Reproduce the manual winning flow (confirmed 2026-11-26): a failed
                    # attempt is retried by REFRESHING the browser — reload the login page,
                    # wait for a fresh bd beacon, re-fill the credentials, and solve a fresh
                    # IP-bound captcha token — NOT by re-POSTing a new token on the stale page.
                    logger.info(
                        f"{tag} Refreshing the browser for retry round {_round}/{_LOGIN_ROUNDS} "
                        f"(reload -> re-prime -> re-fill -> fresh token)..."
                    )
                    fresh = await reprime(_round)
                    if not fresh:
                        logger.warning(
                            f"{tag} Retry {_round}: refresh/re-prime produced no token — stopping"
                        )
                        break
                    captcha_token = fresh
                    # the page's JS context is new after the reload — re-apply the override
                    await _inject_token(captcha_token)
                    await self._human_delay(0.8, 1.6)
                else:
                    logger.info(
                        f"{tag} Re-solving captcha for retry round {_round}/{_LOGIN_ROUNDS} "
                        f"(same page; no reprime callback)..."
                    )
                    self._report("captcha_solving", f"login retry {_round}", stage_for("login"))
                    fresh = None
                    if self.capsolver_key:
                        fresh = await solve_captcha(
                            self.capsolver_key, "capsolver", action="LOGIN_EVISA",
                            website_url=page.url, proxy=self.proxy,
                        )
                    if not fresh:
                        for key in self.anticaptcha_keys:
                            fresh = await solve_captcha(
                                key, "anticaptcha", action="LOGIN_EVISA",
                                website_url=page.url, proxy=self.proxy,
                            )
                            if fresh:
                                break
                    if not fresh:
                        logger.warning(
                            f"{tag} Retry {_round}: no fresh captcha — stopping retries"
                        )
                        break
                    captcha_token = fresh
                    self._report(
                        "captcha_solved", f"login retry len={len(captcha_token)}",
                        stage_for("login"),
                    )

            # Clear again right before the actual submit: on a retry round, reprime()'s own
            # reload (which can take well over a second) runs between the clear() above and
            # here, and if it ever produced a stray redirect that would otherwise be wrongly
            # credited to THIS round's not-yet-fired submit.
            login_status.pop("redirect_seen", None)
            login_status.pop("redirect_from", None)
            login_status.pop("redirect_to", None)
            _submit_info = await _do_submit("auto")
            # If a submit actually fired (a real click, or the XHR/event fallback), do NOT re-fire
            # within the round — a second POST races the first and the server answers the pair with
            # 403. The in-round re-fire exists only for the case where NOTHING fired (a silent no-op).
            _attempts = _submit_info.get("attempts") or []
            _submit_fired = any(
                str(a).startswith("click") or a in ("xhr", "jquery", "requestSubmit", "dispatch")
                for a in _attempts
            )
            _resubmitted = _submit_fired

            logger.info(
                f"{tag} Waiting for login confirmation (round {_round}/{_LOGIN_ROUNDS}, up to 20s)..."
            )
            _round_alert = None
            for i in range(1, 21):
                await asyncio.sleep(1)
                if page.is_closed():
                    break
                # PRIMARY success signal: the 302 redirect seen on the wire (set by
                # _log_login_resp the instant it happens) — this is what a real successful
                # login actually does (confirmed against the human HAR capture), so check it
                # before falling back to the slower page-content scan below.
                if login_status.get("redirect_seen"):
                    logged_in = True
                    logger.info(
                        f"{tag} Login confirmed by 302 redirect after {i}s (round {_round})"
                    )
                    break
                try:
                    content_lower = (await page.content()).lower()
                    url_lower = page.url.lower()
                    if (
                        "user-label" in content_lower
                        or "terminar sessão" in content_lower
                        or "terminar sess&#227;o" in content_lower
                        or "logout" in content_lower
                        or "pedidos" in url_lower
                        or "authentication" not in url_lower
                    ):
                        logged_in = True
                        logger.info(f"{tag} Login confirmed after {i}s (round {_round})")
                        break
                except Exception:
                    continue
                _round_alert = dialog_state.get("last_msg")
                _alert_reject = bool(_round_alert and "erro" in _round_alert.lower())
                _body_reject = _is_reject_body(login_status.get("body"))
                _site_down_reply = login_status.get("status") in SITE_DOWN_STATUSES
                if _alert_reject or _body_reject or _site_down_reply:
                    logger.warning(
                        f"{tag} POST /login rejected -> HTTP "
                        f"{login_status.get('status', '?')} after {i}s (round {_round}); "
                        f"alert={_round_alert!r} "
                        f"body={(login_status.get('body') or '')[:140]!r}"
                    )
                    break
                # If the submit silently didn't fire a POST (no /login response AND no alert)
                # by ~5s, re-fire ONCE via the event strategy. Safe: no POST means the
                # single-use token was NOT consumed, so doLogin hasn't reset the captcha.
                if (
                    not _resubmitted
                    and i >= 5
                    and not login_status.get("status")
                    and not _round_alert
                ):
                    logger.info(
                        f"{tag} No POST /login seen after {i}s — re-firing submit (events strategy)"
                    )
                    await _do_submit("events")
                    _resubmitted = True

            if logged_in:
                break
            # Retry only the two score/transport failures; a 403 (WAF/rate-limit) or anything
            # else is not improved by another token, so stop and let the worker rotate the IP.
            _status = login_status.get("status")
            _body = login_status.get("body")
            # A TRUE low-score reject is HTTP 200 with a {"type":"error"} app body — that is the
            # only case a fresh token on a reload can fix. A 403, or a 200 that returns the bd.js
            # challenge page, is an IP/session block (the generic "erro" alert ALSO fires via the
            # site's $.ajax error handler on a 403, so the alert is NOT a reliable signal) — those
            # must ROTATE the IP (let the worker pick a new proxy), not refresh the same one.
            if (
                _status in SITE_DOWN_STATUSES
                and reprime is not None
                and _site_parks < SITE_DOWN_MAX_PARKS_PER_STEP
            ):
                _site_parks += 1
                if await self._wait_out_5xx("POST /login", _status):
                    logger.info(
                        f"{tag} Round {_round}: HTTP {_status} was the site being down, not a "
                        f"reject — redoing this round after a reload (not counted as a retry)"
                    )
                    _redo_round = True
                    continue
            _is_waf_block = (_status == 403) or _is_bd_challenge(_body)
            _is_score_reject = (_status == 200) and _is_reject_body(_body)
            _is_no_post = not _status
            if _is_waf_block:
                logger.info(
                    f"{tag} Round {_round}: HTTP {_status} is a WAF/bd-challenge block, not a "
                    f"score reject — not retrying this IP; rotating to a new proxy"
                )
                break
            if (_is_score_reject or _is_no_post) and _round < _LOGIN_ROUNDS:
                logger.info(
                    f"{tag} Round {_round} failed "
                    f"({'low-score reject' if _is_score_reject else 'no-POST'}) — "
                    f"refreshing and retrying"
                )
                continue
            break

        # ---- falha: dump html+png e report ----
        _alert = dialog_state.get("last_msg")
        if not logged_in:
            logger.error(
                f"{tag} Login not confirmed. POST /login answered HTTP "
                f"{login_status.get('status', 'no-response-seen')}. Final URL: {page.url}. "
                f"Last alert seen: {_alert!r}"
            )
            try:
                dump_dir = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(dump_dir, exist_ok=True)
                dump_path = os.path.join(
                    dump_dir,
                    f"login_fail_{username_for_dump}_{int(time.time())}.html",
                )
                with open(dump_path, "w", encoding="utf-8") as fh:
                    fh.write(await page.content())
                shot_path = os.path.join(
                    dump_dir, f"login_fail_{username_for_dump}_{int(time.time())}.png"
                )
                await page.screenshot(path=shot_path)
                logger.error(
                    f"{tag} Dumped failure state -> "
                    f"{os.path.relpath(dump_path, WORKING_DIR)}, "
                    f"{os.path.relpath(shot_path, WORKING_DIR)}"
                )
            except Exception as dump_exc:
                logger.warning(f"{tag} Could not dump failure state: {dump_exc}")
            self._report(
                "login_failed",
                f"no confirmation: {_alert}"[:150],
                stage_for("login"),
            )
            return False

        # ---- sucesso: cookies do browser -> curl_cffi ----
        logger.info(f"{tag} Login successful! Operação efetuada com sucesso.")
        self._report_proxy_health(True)
        self._report(
            "login_success", "Operação efetuada com sucesso.", stage_for("login")
        )
        self.session = self._create_session()
        for c in await context.cookies():
            self.session.cookies.set(
                c["name"],
                c["value"],
                domain=(c.get("domain") or "").lstrip("."),
                path=c.get("path") or "/",
            )
        return True

    # =========================================================================
    # STEP 1+2 (hybrid): Login inside a real browser from the very first request
    # =========================================================================

    async def _login_via_donut(self, donut, username, password):
        import time

        provider_name = "BitBrowser" if isinstance(donut, BitBrowserClient) else "Donut"
        logger.info(f"[{provider_name}] Starting login via {provider_name}...")
        profile_id = None
        profile_reused = False
        try:
            # FIX (Fase 2): proxy reusado — a mesma combinação ip:port:user:pass cria o
            # proxy UMA vez no Donut e depois só referencia o id. Evita 1 proxy novo por
            # login na interface do Donut.
            # --- CRIAÇÃO DE PERFIL (BitBrowser ou Donut) ---
            # BitBrowser: proxy + fingerprint vão juntos no create_profile (1 chamada)
            # Donut: proxy é criado separadamente (create_proxy + create_profile = 2 chamadas)
            is_bitbrowser = isinstance(donut, BitBrowserClient)
            
            if is_bitbrowser:
                # === BITBROWSER: proxy + fingerprint numa só chamada ===
                with _donut_lock:
                    profile_id = _donut_profile_ids.get(username)
                if profile_id:
                    try:
                        port = donut.launch(profile_id, headless=False)
                        profile_reused = True
                        logger.info(f"[BitBrowser] Profile reused: {profile_id} (ws: {port[:50]}...)")
                    except Exception as e:
                        logger.warning(f"[BitBrowser] Reuso falhou ({e}) — recriando")
                        with _donut_lock:
                            _donut_profile_ids.pop(username, None)
                        profile_id = None
                if not profile_id:
                    proxy_config = None
                    if self.proxy and self.proxy.get("ip"):
                        proxy_config = {
                            "ip": self.proxy["ip"],
                            "port": self.proxy.get("port"),
                            "username": self.proxy.get("username"),
                            "password": self.proxy.get("password"),
                        }
                    profile_id = donut.create_profile(f"visa-{username}", proxy_config, username)
                    with _donut_lock:
                        _donut_profile_ids[username] = profile_id
                    logger.info(f"[BitBrowser] Profile created: {profile_id}")
                    port = donut.launch(profile_id, headless=False)
                    logger.info(f"[BitBrowser] ws endpoint: {port[:60]}...")
            else:
                # === DONUT: proxy separado + perfil separado (código original) ===
                proxy_id = None
                if self.proxy and self.proxy.get("ip"):
                    pkey = (
                        f"{self.proxy['ip']}:{self.proxy.get('port')}:"
                        f"{self.proxy.get('username') or ''}:{self.proxy.get('password') or ''}"
                    )
                    with _donut_lock:
                        proxy_id = _donut_proxy_ids.get(pkey)
                    if not proxy_id:
                        pname = f"bot-{self.proxy['ip']}-{self.proxy.get('port')}"
                        try:
                            proxy_id = donut.create_proxy(
                                pname, self.proxy["ip"], self.proxy["port"],
                                self.proxy.get("username"), self.proxy.get("password"),
                            )
                            with _donut_lock:
                                _donut_proxy_ids[pkey] = proxy_id
                            logger.info(f"[Donut] Proxy created: {proxy_id}")
                        except Exception as e:
                            logger.warning(f"[Donut] create_proxy failed ({e}) — tentando reusar")
                            proxy_id = None
                    else:
                        logger.info(f"[Donut] Proxy reused: {proxy_id}")
                with _donut_lock:
                    profile_id = _donut_profile_ids.get(username)
                if profile_id:
                    try:
                        port = donut.launch(profile_id, headless=False)
                        profile_reused = True
                        logger.info(f"[Donut] Profile reused: {profile_id} (CDP port: {port})")
                    except Exception as e:
                        logger.warning(f"[Donut] Reuso falhou ({e}) — recriando")
                        with _donut_lock:
                            _donut_profile_ids.pop(username, None)
                        profile_id = None
                if not profile_id:
                    profile_id = donut.create_profile(f"visa-{username}", proxy_id)
                    with _donut_lock:
                        _donut_profile_ids[username] = profile_id
                    logger.info(f"[Donut] Profile created: {profile_id}")
                    port = donut.launch(profile_id, headless=False)
                    logger.info(f"[Donut] CDP port: {port}")
            from patchright.async_api import async_playwright

            async with async_playwright() as pw:
                # BitBrowser retorna ws:// endpoint, Donut retorna porta HTTP
                if port.startswith("ws://") or port.startswith("wss://"):
                    cdp_endpoint = port  # BitBrowser: ws://127.0.0.1:PORT/devtools/browser/UUID
                else:
                    cdp_endpoint = f"http://127.0.0.1:{port}"  # Donut: porta HTTP
                browser = await pw.chromium.connect_over_cdp(cdp_endpoint)
                ctx = (
                    browser.contexts[0]
                    if browser.contexts
                    else await browser.new_context()
                )
                # FIX (2026-10-28): fechar páginas existentes do contexto persistente
                # do Donut antes de criar uma nova. Como o perfil é reusado entre runs,
                # ctx.pages[0] trazia handlers de diálogo/response registados pelo
                # run anterior — quando o novo run registava os seus, ambos disparavam
                # (mesmo bug do duplo handler que afetava o híbrido). step_hybrid_login
                # já faz este for p.close() antes de new_page(); o Donut não fazia.
                for p in ctx.pages:
                    try:
                        await p.close()
                    except Exception:
                        logger.debug('[silent] await p.close() :: Exception')
                page = await ctx.new_page()

                # FIX (2026-10-28): handler ÚNICO partilhado com _login_submit_and_confirm
                # via dialog_state (mesma correção que no caminho híbrido). Antes o handler
                # local usava `nonlocal last_alert_msg` e o de _login_submit_and_confirm
                # registava OUTRO handler com o mesmo nome — ambos disparavam em cada
                # diálogo, o 2º falhava com 'Cannot accept dialog which is already handled!'.
                dialog_state = {"last_msg": None}

                async def _handle_login_dialog(dialog):
                    dialog_state["last_msg"] = dialog.message
                    logger.warning(f"[Donut] alert(): {dialog.message!r}")
                    await dialog.accept()

                page.on("dialog", _handle_login_dialog)

                await page.goto(
                    "https://pedidodevistos.mne.gov.pt/VistosOnline/Authentication.jsp?language=PT",
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                logger.info(f"[Donut] Page: {page.url}")
                loc = page.locator("input[name='username']").first
                try:
                    await loc.wait_for(state="visible", timeout=45000)
                except Exception:
                    title = await page.title()
                    body = (await page.inner_text("body"))[:180]
                    logger.error(f"[Donut] Form missing. title={title!r} body={body!r}")
                    return False

                try:
                    accept_btn = page.locator("#allowAllCookiesBtn").first
                    if await accept_btn.count() == 0:
                        accept_btn = page.get_by_role(
                            "button", name="Aceitar todas"
                        ).first
                    if await accept_btn.count() > 0 and await accept_btn.is_visible():
                        await accept_btn.click(timeout=3000)
                        logger.info("[Donut] Accepted cookie consent banner")
                        await asyncio.sleep(0.6)
                except Exception as cookie_exc:
                    logger.info(
                        f"[Donut] Cookie banner not clicked: {type(cookie_exc).__name__}"
                    )

                await page.fill("input[name='username']", username)
                await page.fill("input[name='password']", password)
                logger.info("[Donut] Filled credentials")

                # FIX (2026-10-27): a lógica widget/solver/submit/confirmação/sync
                # extraída para _login_submit_and_confirm (comum com o híbrido).
                # O donut também ganha o requestSubmit + o fetch in-page
                # determinístico que o híbrido já usava (bugs de submit do
                # caminho donut consertados por herança).
                captcha_token = ""
                widget_token = ""
                if CAPTCHA_CLICK_FIRST:
                    # tenta o checkbox do widget (mesma lógica do híbrido)
                    try:
                        anchor = page.frame_locator(
                            "iframe[src*='recaptcha/enterprise/anchor']"
                        ).locator("#recaptcha-anchor")
                        await anchor.wait_for(state="visible", timeout=15000)
                        await anchor.click()
                        logger.info("[Donut] Clicked the reCAPTCHA checkbox")
                        wait_s = CAPTCHA_WIDGET_WAIT_SECONDS
                        deadline = time.time() + wait_s
                        while time.time() < deadline:
                            await asyncio.sleep(0.5)
                            n = await page.evaluate(
                                "() => { try { const g = (window.grecaptcha && "
                                "window.grecaptcha.enterprise) || window.grecaptcha; "
                                "return (g && g.getResponse) ? "
                                "String(g.getResponse() || '').length : 0; } "
                                "catch (e) { return 0; } }"
                            )
                            if n and n > 0:
                                captcha_token = await page.evaluate(
                                    "() => { const g = (window.grecaptcha && "
                                    "window.grecaptcha.enterprise) || window.grecaptcha; "
                                    "return g.getResponse(); }"
                                )
                                widget_token = captcha_token
                                logger.info(
                                    f"[Donut] Widget issued its own token ({n} chars)"
                                )
                                break
                    except Exception as exc:
                        logger.info(
                            f"[Donut] Checkbox not clicked ({type(exc).__name__})"
                        )
                if not captcha_token:
                    logger.info("[Donut] Solving reCAPTCHA via solver...")
                    self._report("captcha_solving", "login", stage_for("login"))
                    if self.capsolver_key:
                        captcha_token = await solve_captcha(
                            self.capsolver_key,
                            "capsolver",
                            action="LOGIN_EVISA",
                            website_url=page.url,
                            proxy=self.proxy,
                        )
                    if not captcha_token:
                        for key in self.anticaptcha_keys:
                            captcha_token = await solve_captcha(
                                key,
                                "anticaptcha",
                                action="LOGIN_EVISA",
                                website_url=page.url,
                                proxy=self.proxy,
                            )
                            if captcha_token:
                                break
                    if not captcha_token:
                        logger.error("[Donut] Could not solve CAPTCHA")
                        self._report("captcha_failed", "login", stage_for("login"))
                        return False
                    self._report(
                        "captcha_solved",
                        f"login len={len(captcha_token)}",
                        stage_for("login"),
                    )
                logged_in = await self._login_submit_and_confirm(
                    page,
                    ctx,
                    captcha_token,
                    widget_token,
                    tag="[Donut]",
                    username_for_dump=username,
                    dialog_state=dialog_state,
                    username=username,
                    password=password,
                )
                if not logged_in:
                    logger.warning(
                        "[Donut] Login not confirmed — keeping this attempt failed"
                    )
                    return False
                logger.info(f"[{provider_name}] Login success — cookies synced")
                return True
        except Exception as e:
            err_str = str(e)
            logger.error(f"[{provider_name}] Error: {e}")
            # FIX (2026-10-28): circuit breaker estendido para apanhar 429 WAYFERN_INSTANCE_LIMIT_REACHED.
            # Antes só apanhava 402 (plano free). 429 WAYFERN_INSTANCE_LIMIT_REACHED acontece quando
            # o teu plano Donut atinge o limite de instâncias Wayfern ativas — TODOS os logins
            # falham com este erro até subires de plano ou matares instâncias antigas no Donut.
            # Cada login desperdiçava ~6s (criar proxy + tentar criar perfil que falha) antes
            # de cair para o Chromium local. Com o circuit breaker, o primeiro 429 suspende o
            # caminho Donut por DONUT_RUN_BLOCK_SECONDS (default 1h), poupando esse tempo.
            if "402" in err_str:
                mark_donut_run_blocked("402 payment required (plano free)")
            elif "429" in err_str and "WAYFERN_INSTANCE_LIMIT_REACHED" in err_str:
                mark_donut_run_blocked("429 WAYFERN_INSTANCE_LIMIT_REACHED (limite de instâncias)")
            elif "429" in err_str:
                # Outros 429 (rate-limit genérico) — também suspender, mas pode ser temporário
                mark_donut_run_blocked("429 rate-limit")
            return False
        finally:
            # FIX (Fase 2): perfil reusado NÃO é morto no fim — fica registrado em
            # _donut_profile_ids para o próximo run desta conta (fingerprint + cookies
            # consistentes, setup ~15s mais rápido). Só perfis efêmeros eram mortos antes.
            if profile_id and not profile_reused:
                donut.kill(profile_id)
                logger.debug(f"[{provider_name}] Profile killed (ephemeral)")

    async def _hybrid_fill_credentials(self, page, username, password):
        """Fill username/password with human-shaped mouse + typing.

        Extracted 2026-11-26 so the first attempt AND a refresh-retry (reprime) fill the
        form identically. Behaviour is unchanged from the original inline block.
        """
        logger.info("[Hybrid] Filling credentials with human-shaped interaction...")
        for selector, value in [
            ("input[name='username']", username),
            ("input[name='password']", password),
        ]:
            loc = page.locator(selector).first
            box = await loc.bounding_box()
            if box:
                target_x = box["x"] + box["width"] * random.uniform(0.35, 0.65)
                target_y = box["y"] + box["height"] * random.uniform(0.35, 0.65)
                steps = random.randint(15, 25)
                for i in range(steps + 1):
                    t = i / steps
                    x = random.randint(250, 750) * (1 - t) + target_x * t
                    y = random.randint(250, 550) * (1 - t) + target_y * t
                    await page.mouse.move(x, y)
                    await asyncio.sleep(0.01 + t * 0.018)
                await asyncio.sleep(random.uniform(0.12, 0.28))
                await page.mouse.down()
                await asyncio.sleep(random.uniform(0.07, 0.14))
                await page.mouse.up()
                await asyncio.sleep(random.uniform(0.18, 0.35))
            for char in value:
                delay_ms = int(
                    random.uniform(55, 130)
                    + (random.uniform(180, 380) if random.random() < 0.08 else 0)
                )
                await page.keyboard.press(char, delay=delay_ms)
            await asyncio.sleep(random.uniform(0.35, 0.8))

    async def _hybrid_solve_login_captcha(self, page):
        """Solve the login reCAPTCHA via CapSolver (then anticaptcha), IP-bound via self.proxy.

        Used by the first attempt's fallback and by the refresh-retry (reprime). Returns the
        token string, or None if every solver failed.
        """
        return await self._solve_login_captcha_url(page.url)

    async def _solve_login_captcha_url(self, website_url: str) -> Optional[str]:
        token = None
        if self.capsolver_key:
            token = await solve_captcha(
                self.capsolver_key, "capsolver", action="LOGIN_EVISA",
                website_url=website_url, proxy=self.proxy,
            )
        if not token:
            for key in self.anticaptcha_keys:
                token = await solve_captcha(
                    key, "anticaptcha", action="LOGIN_EVISA",
                    website_url=website_url, proxy=self.proxy,
                )
                if token:
                    break
        return token

    async def _solve_login_captcha_timed(self, website_url: str) -> Tuple[Optional[str], float]:
        """Returns (token, time it was issued) so a caller that solved early can tell
        whether the token is still fresh when it finally gets to use it."""
        return await self._solve_login_captcha_url(website_url), time.time()

    async def _take_early_login_token(self, task, label: str) -> Optional[str]:
        """Await a token started early by _solve_login_captcha_timed; None if it failed
        or aged past EARLY_LOGIN_CAPTCHA_MAX_AGE (caller then solves a fresh one)."""
        try:
            tok, solved_at = await task
        except Exception as exc:
            logger.warning(f"[Hybrid] {label}: early captcha failed ({type(exc).__name__})")
            return None
        if not tok:
            return None
        age = time.time() - solved_at
        if age > EARLY_LOGIN_CAPTCHA_MAX_AGE:
            logger.info(
                f"[Hybrid] {label}: early captcha is {age:.0f}s old "
                f"(> {EARLY_LOGIN_CAPTCHA_MAX_AGE:.0f}s) — solving a fresh one"
            )
            return None
        logger.info(
            f"[Hybrid] {label}: using captcha solved in parallel "
            f"(len={len(tok)}, {age:.0f}s old) — no wait"
        )
        return tok

    async def step_hybrid_login(self) -> bool:
        """Login via a real Playwright page instead of httpx/curl_cffi.

        Every cheaper fix (curl_cffi TLS impersonation, disabling the fabricated getTables
        stub, actively waiting for the real one, headless vs non-headless) was tested and
        ruled out individually — the getTables fingerprint beacon (bs_datefuncs.js) never
        fires at all when the SESSION's cookies were born from a non-browser client (httpx/
        curl_cffi) at login, even once Formulario/Schedule.jsp switch to a real browser
        afterward. A known-working reference implementation (visa_api_bot.py) confirms this:
        it never touches httpx for login — the whole session starts inside a real browser.
        Ported here, adapted to this site's CURRENT login form (confirmed directly against
        a live fetch of Authentication.jsp 2026-09-18): input[name=username/password] and
        #loginFormSubmitButton are present on load, no click-through needed to reveal them.
        """
        logger.info("[Step 1+2] Hybrid login (real browser) starting...")
        username = self.account.get("loginUsername")
        password = self.account.get("loginPassword")
        donut = get_donut_or_none()
        if donut:
            return await self._login_via_donut(donut, username, password)

        try:
            pw = await _get_playwright()
        except Exception as e:
            logger.error(f"[Hybrid] Failed to launch Playwright browser: {e}")
            self._report(
                "login_page_failed",
                f"playwright-launch-failed: {e}",
                stage_for("login"),
            )
            return False

        proxy_cfg = None
        if self.proxy and self.proxy.get("ip") and self.proxy.get("port"):
            proxy_cfg = {"server": f"http://{self.proxy['ip']}:{self.proxy['port']}"}
            if self.proxy.get("username"):
                proxy_cfg["username"] = self.proxy["username"]
                proxy_cfg["password"] = self.proxy.get("password") or ""

        # patchright: a PERSISTENT context with real Chrome is what passed BotDetectorLib in
        # the PoC. A new_context off a shared browser leaves patchright's stealth incomplete
        # and the login form never renders (confirmed run 9, 2026-11-24). Each login gets its
        # own user_data_dir; closing the context (in the finally below) tears the browser down.
        import tempfile
        self._login_udd = tempfile.mkdtemp(prefix="patchright_login_")
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=self._login_udd,
            channel="chrome",
            headless=False,
            no_viewport=True,
            locale="en-US",
            proxy=proxy_cfg,
            args=[],
        )
        page = None
        early_captcha_task = None
        try:
            await stealth_async(context)
            # BROWSER MILITAR (2026-11-05): route interception também no contexto do
            # login — menos tráfego/ruído enquanto o híbrido navega. Non-fatal.
            if BROWSER_MILITAR:
                try:
                    await self._setup_lightweight_browser(context)
                except Exception as _mil_exc:
                    logger.warning(
                        f"[LightBrowser] setup no contexto de login falhou (non-fatal): "
                        f"{type(_mil_exc).__name__}: {_mil_exc}"
                    )
            # FIX (2026-11-24): removido o bloco de limpeza de cache via new_cdp_session.
            # Com patchright, abrir uma sessão CDP explícita (Runtime/Network) re-expõe a
            # automação que o patchright esconde — e o BotDetectorLib testa justamente CDP.
            # O contexto persistente já nasce com perfil/cache vazios, por isso a limpeza era
            # redundante. Sem este bloco, o challenge passa (validado no PoC patchright, que
            # nunca abre uma sessão CDP).
            # FIX (2026-11-24): REUSE the persistent context's initial page instead of closing
            # all pages and calling new_page(). Closing the only page of a persistent context can
            # tear the browser down, after which new_page() fails with
            # "Protocol error (Target.createTarget): Failed to open a new tab" (seen run 17).
            page = context.pages[0] if context.pages else await context.new_page()
            # close any EXTRA pages (keep the first)
            for p in context.pages[1:]:
                try:
                    await p.close()
                except Exception:
                    pass

            # AjaxSucceeded()/AjaxFailed() (confirmed via a live fetch of Authentication.jsp)
            # report the REAL reason for a rejected login via alert(resultObj.description) for
            # error/ReCaptchaError/secblock cases — and a genuine success does NOT navigate away,
            # it just calls location.reload() on the same URL. Without a dialog handler, that
            # alert() sits there blocking page JS silently (Playwright auto-dismisses dialogs it
            # has no handler for, but we'd never see WHY), which is very likely why failures here
            # have looked like a silent timeout instead of a legible error every time so far.
            # FIX (2026-10-28): handler ÚNICO partilhado com _login_submit_and_confirm
            # via dialog_state (dict com 'last_msg'). Antes, este handler era registado
            # aqui E _login_submit_and_confirm registava OUTRO com o mesmo nome — ambos
            # disparavam em cada diálogo, o 2º falhava com 'Cannot accept dialog which is
            # already handled!'. Agora só há um; _login_submit_and_confirm LÊ o estado
            # via dialog_state.get('last_msg').
            dialog_state = {"last_msg": None}

            async def _handle_login_dialog(dialog):
                dialog_state["last_msg"] = dialog.message
                logger.warning(f"[Hybrid] alert(): {dialog.message!r}")
                await dialog.accept()

            page.on("dialog", _handle_login_dialog)

            # Watch the site's bot-detection beacon on the LOGIN page.
            # bootstrap-datefunctions.min.js (the renamed bs_datefuncs.js) fetches
            # jquery.mCustomPage.concat.min.js and then POSTs an encrypted fingerprint to
            # /VistosOnline/js/jquery.getTables/<md5>. That POST is how this origin decides a
            # session is real, and the body our 403s carry is BD_problm.jsp — the same tier's
            # refusal page. In the one HAR of a login that worked, the beacon landed 23s BEFORE
            # the login POST. We have logged 1337 of these beacons — every one of them from the
            # Formulario page, never from here, because this is the first time we look.
            bd = {"loader": None, "beacon": None, "path": None}

            async def _log_bd(resp):
                try:
                    if "mCustomPage.concat.min.js" in resp.url:
                        bd["loader"] = resp.status
                        logger.info(f"[Hybrid] BD loader fetched -> {resp.status}")
                    elif "/js/jquery.getTables/" in resp.url:
                        bd["beacon"] = resp.status
                        bd["path"] = resp.url.rsplit("/", 1)[-1]
                        try:
                            body = (await resp.text())[:120]
                        except Exception:
                            body = "<unreadable>"
                        logger.info(
                            f"[Hybrid] BD BEACON {resp.status} "
                            f"md5={bd['path']} body={body!r}"
                        )
                except Exception:
                    logger.debug('[silent] ) :: Exception')

            page.on("response", _log_bd)

            login_url = (
                f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}"
            )
            if EARLY_LOGIN_CAPTCHA and not CAPTCHA_CLICK_FIRST and not CAPTCHA_WIDGET_ONLY:
                early_captcha_task = asyncio.create_task(
                    self._solve_login_captcha_timed(login_url)
                )
                logger.info("[Hybrid] Login captcha solve started in parallel with page load")
            async def _load_login_page(label, on_resume=None) -> bool:
                """goto the login page, accept the cookie banner, wait for the BD beacon.
                If the site answers 5xx (on the page itself or on the BD loader) this parks
                until it is back and loads again — the browser stays open, nothing is spent.
                Returns False only when giving up on a site that stays down."""
                parks = 0
                while True:
                    bd["beacon"] = None
                    bd["loader"] = None
                    logger.info(f"[Hybrid] Navigating to {login_url} ({label})")
                    # FIX (2026-11-24): wait_until="commit" em vez de "domcontentloaded".
                    # Através de um proxy residencial, o DOMContentLoaded espera que TODOS os
                    # scripts bloqueantes sejam descarregados e executados — ultrapassava os 60s.
                    # "commit" devolve assim que chegam os headers (~2s); o beacon loop e o
                    # wait_for do campo username esperam o resto explicitamente.
                    nav = await page.goto(login_url, wait_until="commit", timeout=60000)
                    down = None
                    where = "login page"
                    if nav is not None and nav.status in SITE_DOWN_STATUSES:
                        down = nav.status
                    else:
                        await self._human_delay(1.5, 3.0)
                        # allowAllCookies() sets the real user_consent cookie (and loads GA) —
                        # the server checks for it before /slots. Click it for real.
                        try:
                            accept_btn = page.locator("#allowAllCookiesBtn").first
                            if await accept_btn.count() > 0 and await accept_btn.is_visible():
                                await self._human_delay(0.5, 1.2)
                                await accept_btn.click(timeout=3000)
                                logger.info("[Hybrid] Accepted cookie consent banner")
                                await self._human_delay(0.5, 1.0)
                        except Exception as cookie_exc:
                            logger.debug(
                                f"[Hybrid] Cookie consent banner not handled: {cookie_exc}"
                            )
                        # Wait for the bot-detection beacon EVENT-DRIVEN (it fires ~2-5s after
                        # the goto), moving the pointer meanwhile so the BD tier has a human
                        # signal to measure. Stop early if its loader came back 5xx.
                        bd_deadline = asyncio.get_event_loop().time() + BD_BEACON_WAIT_SECONDS
                        while (
                            bd["beacon"] is None
                            and bd["loader"] not in SITE_DOWN_STATUSES
                            and asyncio.get_event_loop().time() < bd_deadline
                        ):
                            try:
                                await page.mouse.move(
                                    random.randint(200, 800), random.randint(150, 500), steps=8
                                )
                            except Exception:
                                logger.debug('[silent] mouse move :: Exception')
                            await asyncio.sleep(0.5)
                        if bd["beacon"] is None and bd["loader"] in SITE_DOWN_STATUSES:
                            down, where = bd["loader"], "BD loader"
                    if down is None:
                        return True
                    parks += 1
                    _t_park = time.time()
                    if parks > SITE_DOWN_MAX_PARKS_PER_STEP or not await self._wait_out_5xx(
                        where, down
                    ):
                        logger.error(f"[Hybrid] Site still answering {down} on {where} — giving up")
                        return False
                    # only after a real park (an isolated hit pauses ~3s; its token is fresh)
                    if on_resume is not None and time.time() - _t_park > 20:
                        on_resume()

            def _restart_initial_early_captcha():
                # The site was down for a while: the in-flight token would be stale by the
                # time the form is ready. Start a fresh one in parallel with the reload.
                nonlocal early_captcha_task
                if early_captcha_task is not None:
                    if not early_captcha_task.done():
                        early_captcha_task.cancel()
                    early_captcha_task = asyncio.create_task(
                        self._solve_login_captcha_timed(login_url)
                    )

            if not await _load_login_page("initial", _restart_initial_early_captcha):
                self._report("login_page_failed", "site-down: gave up waiting", stage_for("login"))
                return False
            # FIX (2026-12-03): the WAF's block page ("Request could not be processed ...
            # IP: <exit ip>") used to fall through to a 90s wait for a login form that never
            # comes (+ a wasted captcha), and the proxy was never rested. Rest it and fail fast
            # so the retry starts on a different exit IP.
            try:
                _page_text = await page.evaluate(
                    "() => ((document.title || '') + ' ' + "
                    "(document.body ? document.body.innerText.slice(0, 600) : '')).toLowerCase()")
            except Exception:
                _page_text = ""
            if any(m in _page_text for m in _WAF_BLOCK_PAGE_MARKERS):
                logger.error("[Hybrid] Login page answered with the WAF block page "
                             "('Request could not be processed') — this exit IP is blocked")
                note_proxy_blocked(self.proxy, "WAF block page: Request could not be processed")
                self._report("login_failed", "waf-block-page", stage_for("login"))
                return False
            try:
                cookie_names = [c["name"] for c in await context.cookies()]
            except Exception:
                cookie_names = []
            if bd["beacon"] is None:
                logger.warning(
                    f"[Hybrid] BD beacon never fired on the login page in "
                    f"{BD_BEACON_WAIT_SECONDS}s (loader={bd['loader']}); "
                    f"cookies={cookie_names}"
                )
                if BD_REQUIRE_BEACON:
                    self._report("login_failed", "bd-beacon-absent", stage_for("login"))
                    self._report_proxy_health(
                        False, "BD beacon never fired on the login page"
                    )
                    return False
            else:
                logger.info(
                    f"[Hybrid] BD beacon in hand before login; cookies={cookie_names}"
                )

            # reCAPTCHA Enterprise loads async — let it finish before we touch the widget.
            # FIX (velocidade): 2-4s -> 1-2s. O widget já está no DOM quando o form aparece
            # (o wait_for abaixo cobre o caso de não estar); o tempo extra não muda o
            # resultado e somava ~20s/run em média.
            await asyncio.sleep(random.uniform(1.0, 2.0))

            user_loc = page.locator("input[name='username']").first
            # FIX (2026-11-24): 20s -> 90s. The BotDetectorLib JS challenge must run, validate,
            # set the cookie and reload before the real login form renders, and through a
            # residential proxy that takes anywhere from ~10s to ~140s (browser-validated). 20s
            # abandoned slow-but-valid proxies right as the form was about to appear.
            await user_loc.wait_for(state="visible", timeout=90000)
            await self._human_delay(0.5, 1.0)

            await self._hybrid_fill_credentials(page, username, password)

            curr_url = page.url

            # Try the page's OWN checkbox before substituting a solver token.
            # POST /login answers 403 even from a real browser that holds the site's own consent
            # cookie, types like a person and passes the page's client-side captcha check — and
            # the check passes only because we overwrite grecaptcha.getResponse() with a token
            # minted somewhere else. The server then asks Google to assess that token, and the
            # assessment carries where it was solved. The reference session we are chasing does
            # not substitute anything: its screenshots show the real widget, an image challenge,
            # and a ticked box. On a clean ISP exit IP the checkbox frequently passes with no
            # challenge at all, and a token the widget itself issued is the one thing we have
            # never actually put in front of this endpoint.
            captcha_token = None
            if CAPTCHA_CLICK_FIRST:
                try:
                    anchor = page.frame_locator(
                        "iframe[src*='recaptcha/enterprise/anchor']"
                    ).locator("#recaptcha-anchor")
                    await anchor.wait_for(state="visible", timeout=10000)
                    # FIX (2026-11-25): a bare anchor.click() teleports the pointer, which reCAPTCHA
                    # v2 Enterprise reads as botty -> it opens the image challenge instead of
                    # auto-passing, and the resulting CapSolver token scores too low for LOGIN_EVISA
                    # (server answers {"type":"error"}). A human on this same clean IP passes with a
                    # ticked box. So approach the checkbox with human-shaped mouse motion (curved,
                    # multi-step, jittered, with a realistic press delay) before clicking, which lifts
                    # the behavioural score enough for the widget to issue its OWN high-trust token.
                    _clicked_human = False
                    try:
                        box = await anchor.bounding_box()
                        if box:
                            import random as _rnd
                            cx = box["x"] + box["width"] / 2 + _rnd.uniform(-3, 3)
                            cy = box["y"] + box["height"] / 2 + _rnd.uniform(-3, 3)
                            # start a bit away from the target, then glide in over several steps
                            sx = cx + _rnd.uniform(-160, -60)
                            sy = cy + _rnd.uniform(-90, 90)
                            await page.mouse.move(sx, sy, steps=_rnd.randint(6, 12))
                            await asyncio.sleep(_rnd.uniform(0.08, 0.22))
                            # a curved approach via one waypoint
                            wx = (sx + cx) / 2 + _rnd.uniform(-20, 20)
                            wy = (sy + cy) / 2 + _rnd.uniform(-20, 20)
                            await page.mouse.move(wx, wy, steps=_rnd.randint(8, 16))
                            await asyncio.sleep(_rnd.uniform(0.05, 0.15))
                            await page.mouse.move(cx, cy, steps=_rnd.randint(12, 26))
                            await asyncio.sleep(_rnd.uniform(0.15, 0.45))
                            await page.mouse.click(cx, cy, delay=_rnd.randint(45, 120))
                            _clicked_human = True
                    except Exception as _mv_exc:
                        logger.debug(
                            f"[Hybrid] human-mouse checkbox click failed "
                            f"({type(_mv_exc).__name__}) — using plain click"
                        )
                    if not _clicked_human:
                        await anchor.click()
                    logger.info(
                        f"[Hybrid] Clicked the reCAPTCHA checkbox "
                        f"({'human-mouse' if _clicked_human else 'plain'}) — waiting up to "
                        f"{CAPTCHA_WIDGET_WAIT_SECONDS:.0f}s for the widget"
                    )
                    for _ in range(int(CAPTCHA_WIDGET_WAIT_SECONDS * 2)):
                        await asyncio.sleep(0.5)
                        n = await page.evaluate(
                            "() => { try { const g = (window.grecaptcha && "
                            "window.grecaptcha.enterprise) || window.grecaptcha; "
                            "return g && g.getResponse ? String(g.getResponse() || '').length : 0; } "
                            "catch (e) { return 0; } }"
                        )
                        if n and n > 0:
                            captcha_token = await page.evaluate(
                                "() => { const g = (window.grecaptcha && "
                                "window.grecaptcha.enterprise) || window.grecaptcha; "
                                "return g.getResponse(); }"
                            )
                            logger.info(
                                f"[Hybrid] Widget issued its own token ({n} chars) — "
                                f"no solver substitution needed"
                            )
                            break
                    if not captcha_token:
                        logger.info(
                            "[Hybrid] Checkbox did not resolve on its own "
                            "(challenge shown or still pending) — falling back to the solver"
                        )
                        # Clicking the checkbox opens an image challenge, and that overlay sits on
                        # top of the page: a screenshot of this exact failure shows "Selecione
                        # todas as imagens com bicicletas" covering the login form, and the submit
                        # click below then lands on the overlay instead of the button — no POST
                        # /login is made at all, which is why the run reported "no-response-seen"
                        # with no alert. Dismiss the challenge before substituting a token.
                        try:
                            await page.evaluate(
                                "() => { const g = (window.grecaptcha && "
                                "window.grecaptcha.enterprise) || window.grecaptcha; "
                                "if (g && g.reset) g.reset(); }"
                            )
                            await asyncio.sleep(1.0)
                            logger.info(
                                "[Hybrid] Reset the widget to clear the challenge overlay"
                            )
                        except Exception as reset_exc:
                            logger.warning(
                                f"[Hybrid] Could not reset the widget: "
                                f"{type(reset_exc).__name__}"
                            )
                except Exception as exc:
                    logger.info(
                        f"[Hybrid] Could not drive the checkbox "
                        f"({type(exc).__name__}) — falling back to the solver"
                    )

            widget_token = (
                captcha_token  # non-empty only if the widget itself issued one
            )
            if captcha_token:
                self._report(
                    "captcha_solved",
                    f"login widget len={len(captcha_token)}",
                    stage_for("login"),
                )
            elif CAPTCHA_WIDGET_ONLY:
                logger.error(
                    "[Hybrid] Widget issued no token and CAPTCHA_WIDGET_ONLY is set — "
                    "not substituting a solver token; rotating the exit IP instead"
                )
                self._report(
                    "login_failed", "widget-token-unavailable", stage_for("login")
                )
                self._report_proxy_health(
                    False, "reCAPTCHA widget would not pass on this IP"
                )
                return False
            if not captcha_token and early_captcha_task is not None:
                captcha_token = await self._take_early_login_token(
                    early_captcha_task, "round 1"
                )
                early_captcha_task = None
            if not captcha_token:
                logger.info("[Hybrid] Solving reCAPTCHA...")
                self._report("captcha_solving", "login", stage_for("login"))
            if not captcha_token and self.capsolver_key:
                captcha_token = await solve_captcha(
                    self.capsolver_key,
                    "capsolver",
                    action="LOGIN_EVISA",
                    website_url=curr_url,
                    proxy=self.proxy,
                )
            if not captcha_token:
                for key in self.anticaptcha_keys:
                    captcha_token = await solve_captcha(
                        key,
                        "anticaptcha",
                        action="LOGIN_EVISA",
                        website_url=curr_url,
                        proxy=self.proxy,
                    )
                    if captcha_token:
                        break
            if not captcha_token:
                logger.error("[Hybrid] Could not solve CAPTCHA")
                self._report("captcha_failed", "login", stage_for("login"))
                return False
            self._report(
                "captcha_solved", f"login len={len(captcha_token)}", stage_for("login")
            )

            # reprime (2026-11-26): on a retry round, _login_submit_and_confirm calls this to
            # REFRESH the browser and redo the whole sequence — reload the login page, wait for
            # a fresh bd beacon, re-fill the credentials, solve a fresh IP-bound token — exactly
            # the manual flow that worked (fail -> refresh -> retry -> success). Returns the
            # fresh token, or None if the reload/beacon/form/solve could not be re-established.
            async def _reprime_steps(round_no, early):
                logger.info(
                    f"[Hybrid] Refresh for retry {round_no}: reloading {login_url}"
                )

                def _restart_retry_early_captcha():
                    if early["task"] is not None:
                        if not early["task"].done():
                            early["task"].cancel()
                        early["task"] = asyncio.create_task(
                            self._solve_login_captcha_timed(login_url)
                        )

                # reload + cookie banner + wait for a FRESH bd beacon (the POST needs its
                # signature); parks through a site outage instead of failing the round
                try:
                    loaded = await _load_login_page(
                        f"retry {round_no}", _restart_retry_early_captcha
                    )
                except Exception as nav_exc:
                    logger.warning(
                        f"[Hybrid] Retry {round_no}: reload failed "
                        f"({type(nav_exc).__name__}: {nav_exc})"
                    )
                    note_proxy_blocked(self.proxy, nav_exc)
                    return None
                if not loaded:
                    return None
                try:
                    _rtext = await page.evaluate(
                        "() => ((document.title || '') + ' ' + "
                        "(document.body ? document.body.innerText.slice(0, 600) : '')).toLowerCase()")
                except Exception:
                    _rtext = ""
                if any(m in _rtext for m in _WAF_BLOCK_PAGE_MARKERS):
                    logger.error(f"[Hybrid] Retry {round_no}: WAF block page — exit IP blocked")
                    note_proxy_blocked(self.proxy, "WAF block page: Request could not be processed")
                    return None
                if bd["beacon"] is None:
                    logger.warning(
                        f"[Hybrid] Retry {round_no}: BD beacon did not re-fire "
                        f"(loader={bd['loader']})"
                    )
                    if BD_REQUIRE_BEACON:
                        return None
                # wait for the form and re-fill, then solve a fresh token
                try:
                    _ul = page.locator("input[name='username']").first
                    await _ul.wait_for(state="visible", timeout=90000)
                    await self._human_delay(0.5, 1.0)
                    await self._hybrid_fill_credentials(page, username, password)
                except Exception as fill_exc:
                    logger.warning(
                        f"[Hybrid] Retry {round_no}: could not re-fill the form "
                        f"({type(fill_exc).__name__}: {fill_exc})"
                    )
                    return None
                logger.info(
                    f"[Hybrid] Re-solving captcha after refresh (retry {round_no})..."
                )
                self._report("captcha_solving", f"login retry {round_no}", stage_for("login"))
                tok = None
                if early["task"] is not None:
                    _task, early["task"] = early["task"], None
                    tok = await self._take_early_login_token(_task, f"retry {round_no}")
                if not tok:
                    tok = await self._hybrid_solve_login_captcha(page)
                if tok:
                    self._report(
                        "captcha_solved", f"login retry len={len(tok)}", stage_for("login")
                    )
                return tok

            async def _reprime(round_no):
                # Same idea as round 1: the retry's fresh token is solved while the page
                # reloads, the beacon re-fires and the credentials are retyped, not after.
                early = {"task": None}
                if EARLY_LOGIN_CAPTCHA and not CAPTCHA_CLICK_FIRST and not CAPTCHA_WIDGET_ONLY:
                    early["task"] = asyncio.create_task(
                        self._solve_login_captcha_timed(login_url)
                    )
                try:
                    return await _reprime_steps(round_no, early)
                finally:
                    if early["task"] is not None and not early["task"].done():
                        early["task"].cancel()

            # FIX (2026-10-27): injeção/submit/confirmação/sync extraídos para
            # _login_submit_and_confirm (comum com o caminho Donut). O fluxo é o
            # MESMO que acabou de agendar 4x — só mudou o lugar onde mora.
            logged_in = await self._login_submit_and_confirm(
                page,
                context,
                captcha_token,
                widget_token,
                tag="[Hybrid]",
                username_for_dump=username,
                dialog_state=dialog_state,
                reprime=_reprime,
                username=username,
                password=password,
            )
            if not logged_in:
                return False
            self._login_page_html = await page.content()
            logger.debug(
                f"[Hybrid] Session cookies after login: {dict(self.session.cookies)}"
            )
            if REUSE_LOGIN_BROWSER:
                # Hand this already-validated real-Chrome session to the Formulario leg
                # instead of closing it and making that leg start a fresh context, inject
                # copied cookies and re-pass the bot wall from scratch (~56s avg observed).
                for event, handler in (
                    ("dialog", _handle_login_dialog),
                    ("response", _log_bd),
                    ("response", getattr(self, "_login_resp_listener", None)),
                ):
                    if handler is not None:
                        try:
                            page.remove_listener(event, handler)
                        except Exception:
                            logger.debug(f"[silent] remove_listener({event}) :: Exception")
                self._login_context = context
                self._login_page = page
                logger.info("[Hybrid] Keeping the logged-in browser open for the Formulario leg")
            return True
        except Exception as e:
            logger.error(f"[Hybrid] Unexpected error: {type(e).__name__}: {e}")
            note_proxy_blocked(self.proxy, e)
            self._report(
                "login_failed", f"hybrid error: {type(e).__name__}", stage_for("login")
            )
            return False
        finally:
            if early_captcha_task is not None and not early_captcha_task.done():
                early_captcha_task.cancel()
            if getattr(self, "_login_context", None) is context:
                # Handed to the Formulario leg; run()'s finally closes it and removes the
                # profile dir once the whole flow is done.
                pass
            else:
                if page is not None:
                    try:
                        await context.close()
                    except Exception:
                        logger.debug('[silent] await context.close() :: Exception')
                self._remove_login_profile()

    async def _swap_proxy_keep_session(self, why: str, resume_url: str,
                                       must_contain: Optional[str] = None):
        """FIX (2026-12-03): the exit proxy died AFTER login. Instead of a full re-login
        (captcha + bd.js + Questionário again), move the logged-in session to a new proxy:
        copy the browser's cookies (stored locally, so a dead proxy doesn't matter), open a
        fresh real-Chrome context on another proxy, inject them, load `resume_url` and check
        the session is still alive there. Returns the new page, or None — the caller then
        falls back to the old behaviour (re-login). self._swap_fail says why it failed.

        Whether this origin accepts a session from a new IP is checked live on every swap
        and logged ("[ProxySwap] ... session KEPT" / "session REJECTED")."""
        global _proxy_swap_stats
        self._swap_fail = None
        username = self.account.get("loginUsername", "?")
        if not PROXY_SWAP_KEEP_SESSION:
            self._swap_fail = "disabled"
            return None
        self._swap_count = getattr(self, "_swap_count", 0) + 1
        if self._swap_count > PROXY_SWAP_MAX_PER_SESSION:
            self._swap_fail = "max-swaps"
            logger.warning(f"[ProxySwap] {username}: already swapped "
                           f"{PROXY_SWAP_MAX_PER_SESSION}x this session — re-login instead")
            return None
        old_ctx = getattr(self, "_pw_context", None) or getattr(self, "_login_context", None)
        if old_ctx is None:
            self._swap_fail = "no-browser"
            return None
        new_proxy = None
        for _ in range(5):  # round-robin can hand back the current (dead) one
            cand = get_unassigned_proxy(scout=bool(self.account.get("is_scout", False)))
            if cand and not (self.proxy and cand.get("id") == self.proxy.get("id")):
                new_proxy = cand
                break
        if not new_proxy:
            self._swap_fail = "no-proxy"
            logger.warning(f"[ProxySwap] {username}: no other proxy free — can't swap")
            return None
        old_disp = f"{(self.proxy or {}).get('ip')}:{(self.proxy or {}).get('port')}"
        new_disp = f"{new_proxy['ip']}:{new_proxy['port']}"
        try:
            cookies = await asyncio.wait_for(old_ctx.cookies(), timeout=10)
        except Exception as exc:
            self._swap_fail = "cookies-unreadable"
            logger.warning(f"[ProxySwap] {username}: could not read cookies "
                           f"({type(exc).__name__}) — re-login instead")
            return None
        logger.warning(f"[ProxySwap] {username}: proxy {old_disp} died during {why} — moving "
                       f"the logged-in session ({len(cookies)} cookies) to {new_disp}, "
                       f"no re-login")
        t0 = time.time()
        import tempfile
        new_udd = tempfile.mkdtemp(prefix="patchright_login_")
        proxy_cfg = {"server": f"http://{new_proxy['ip']}:{new_proxy['port']}"}
        if new_proxy.get("username"):
            proxy_cfg["username"] = new_proxy["username"]
            proxy_cfg["password"] = new_proxy.get("password") or ""
        new_ctx = None
        try:
            pw = await _get_playwright()
            new_ctx = await pw.chromium.launch_persistent_context(
                user_data_dir=new_udd, channel="chrome", headless=False,
                no_viewport=True, locale="en-US", proxy=proxy_cfg, args=[],
            )
            await stealth_async(new_ctx)
            if BROWSER_MILITAR:
                try:
                    await self._setup_lightweight_browser(new_ctx)
                except Exception:
                    pass
            await new_ctx.add_cookies(cookies)
            page = new_ctx.pages[0] if new_ctx.pages else await new_ctx.new_page()

            async def _accept_dialog(dialog):
                try:
                    await dialog.accept()
                except Exception:
                    pass

            page.on("dialog", _accept_dialog)
            resp = await page.goto(resume_url, wait_until="domcontentloaded", timeout=45000)
            code = resp.status if resp else None
            body = await page.evaluate(
                "() => document.documentElement ? document.documentElement.outerHTML : ''")
            if code in SITE_DOWN_STATUSES:
                raise RuntimeError(f"site answered HTTP {code}")
            if _is_session_lost_text(body, page.url):
                self._swap_fail = "session-lost"
                _proxy_swap_stats["rejected"] += 1
                logger.error(f"[ProxySwap] {username}: session REJECTED on the new IP "
                             f"(url={page.url[:70]}) — the site ties it to the IP; re-login "
                             f"[swaps kept={_proxy_swap_stats['kept']} "
                             f"rejected={_proxy_swap_stats['rejected']}]")
                raise _SwapAbort()
            if must_contain and must_contain.lower() not in body.lower():
                self._swap_fail = "page-incomplete"
                logger.error(f"[ProxySwap] {username}: {resume_url.split('/')[-1][:40]} loaded "
                             f"on the new IP but without '{must_contain}' — re-login")
                raise _SwapAbort()
        except _SwapAbort:
            if new_ctx is not None:
                try:
                    await new_ctx.close()
                except Exception:
                    pass
            shutil.rmtree(new_udd, ignore_errors=True)
            return None
        except Exception as exc:
            self._swap_fail = self._swap_fail or "new-proxy-failed"
            note_proxy_blocked(new_proxy, exc)
            logger.error(f"[ProxySwap] {username}: new proxy {new_disp} failed too "
                         f"({type(exc).__name__}: {str(exc)[:80]}) — re-login")
            if new_ctx is not None:
                try:
                    await new_ctx.close()
                except Exception:
                    pass
            shutil.rmtree(new_udd, ignore_errors=True)
            return None

        # Success — retire the old browser, point everything at the new one.
        was_pw = getattr(self, "_pw_context", None) is old_ctx
        was_login = getattr(self, "_login_context", None) is old_ctx
        try:
            await old_ctx.close()
        except Exception:
            pass
        self._remove_login_profile()
        self._login_udd = new_udd
        if was_pw or getattr(self, "_pw_context", None) is None:
            self._pw_context, self._pw_page = new_ctx, page
        if was_login:
            self._login_context, self._login_page = new_ctx, page
        self._swapped = (new_ctx, page)
        self.proxy = new_proxy
        try:
            if self.session:
                self.session.close()
        except Exception:
            pass
        self.session = self._create_session()
        for c in cookies:
            try:
                self.session.cookies.set(c["name"], c["value"],
                                         domain=c.get("domain"), path=c.get("path") or "/")
            except Exception:
                pass
        _proxy_swap_stats["kept"] += 1
        logger.warning(f"[ProxySwap] {username}: session KEPT on {new_disp} "
                       f"({time.time() - t0:.0f}s, no login/captcha) "
                       f"[swaps kept={_proxy_swap_stats['kept']} "
                       f"rejected={_proxy_swap_stats['rejected']}]")
        self._report("proxy_swapped", f"{old_disp} -> {new_disp} during {why}",
                     stage_for("formulario"))
        return page

    def _remove_login_profile(self):
        """Delete the per-login persistent-context profile dir so it does not leak disk
        (each is ~20-30MB; without this the temp drive fills up over a run)."""
        _udd = getattr(self, "_login_udd", None)
        if _udd and os.path.isdir(_udd):
            try:
                import shutil
                shutil.rmtree(_udd, ignore_errors=True)
            except Exception:
                logger.debug('[silent] rmtree(_login_udd) :: Exception')
        self._login_udd = None

    # =========================================================================
    # STEP 1: Load login page and get session cookies (unused — kept for reference,
    # superseded by step_hybrid_login above)
    # =========================================================================
    async def step_load_login_page(self) -> bool:
        logger.info("[Step 1] Loading login page...")
        self.session = self._create_session()

        url = f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}"
        try:
            resp = self.session.get(url)
        except (
            httpx.ProxyError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            curl_exceptions.ProxyError,
            curl_exceptions.ConnectionError,
            curl_exceptions.ConnectTimeout,
            curl_exceptions.CurlError,
        ) as e:
            logger.error(f"[Step 1] Proxy/connection error: {type(e).__name__}: {e}")
            handle_proxy_exception(self, e, "Step 1")
            self._report(
                "login_page_failed",
                f"proxy/connect error: {type(e).__name__}",
                stage_for("login"),
            )
            return False
        except (
            httpx.ReadTimeout,
            curl_exceptions.ReadTimeout,
            curl_exceptions.Timeout,
        ):
            logger.error("[Step 1] Read timeout loading login page")
            self._report("login_page_failed", "read timeout", stage_for("login"))
            return False

        if resp.status_code != 200:
            logger.error(f"[Step 1] Failed to load login page: {resp.status_code}")
            self._report(
                "login_page_failed", f"http {resp.status_code}", stage_for("login")
            )
            return False

        # A successful, well-formed response through this proxy is itself a positive signal.
        self._report_proxy_health(True)

        self._login_page_html = resp.text
        cookies = dict(self.session.cookies)
        logger.info(f"[Step 1] Login page loaded. Cookies: {list(cookies.keys())}")
        logger.debug(
            f"[Step 1] Response status={resp.status_code} headers={dict(resp.headers)}"
        )
        logger.debug(f"[Step 1] Cookie values: {cookies}")
        if "Vistos_sid" not in cookies:
            logger.warning("[Step 1] Vistos_sid cookie not found!")

        # The cookies a real browser ends up with after clicking "Accept all", reproduced for the
        # HTTP leg. A capture of the partner's live session shows exactly three beyond the server's
        # own: user_consent=1, stats_ga, stats_ga_BRJX0W80X8 — and NOT _USER_CONSENT, which we used
        # to invent here from an md5 of Vistos_sid. The site never sets that name, so it was a
        # header only a bot would send, on every request including /slots, to an origin whose
        # reCAPTCHA Enterprise assessment is exactly what decides whether /slots answers at all.
        cookie_domain = "pedidodevistos.mne.gov.pt"
        self.session.cookies.set("user_consent", "1", domain=cookie_domain, path="/")
        ga_client_id = f"{random.randint(100000000, 999999999)}.{int(time.time())}"
        ga_session = f"GS2.4.s{int(time.time())}$o1$g1$t{int(time.time())}$j0$l0$h0"
        self.session.cookies.set(
            "stats_ga", f"GA1.4.{ga_client_id}", domain=cookie_domain, path="/"
        )
        self.session.cookies.set(
            "stats_ga_BRJX0W80X8", ga_session, domain=cookie_domain, path="/"
        )

        # getTables fingerprint check — required before every successful step transition
        # per the roadmap (see _do_fingerprint_check's docstring).
        self._do_fingerprint_check(self._login_page_html, url)

        self._report("login_page_loaded", None, stage_for("login"))
        await self._human_delay(1.0, 2.0)
        return True

    # =========================================================================
    # STEP 2: Solve CAPTCHA and Login
    # =========================================================================
    async def step_login(self) -> bool:
        username = self.account.get("loginUsername")
        password = self.account.get("loginPassword")
        logger.info(f"[Step 2] Logging in as {username}...")

        login_page_url = (
            f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}"
        )
        self._do_fingerprint_check(
            getattr(self, "_login_page_html", ""), login_page_url
        )

        self._report("captcha_solving", "login", stage_for("login"))
        captcha_token = None
        captcha_solved_at = None

        if self.capsolver_key:
            captcha_token = await solve_captcha(
                self.capsolver_key,
                "capsolver",
                action="LOGIN_EVISA",
                website_url=f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}",
                proxy=self.proxy,
            )
            if captcha_token:
                captcha_solved_at = time.time()

        if not captcha_token:
            for key in self.anticaptcha_keys:
                captcha_token = await solve_captcha(
                    key,
                    "anticaptcha",
                    action="LOGIN_EVISA",
                    website_url=f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}",
                    proxy=self.proxy,
                )
                if captcha_token:
                    captcha_solved_at = time.time()
                    break

        if not captcha_token:
            logger.error("[Step 2] Could not solve CAPTCHA")
            self._report("captcha_failed", "login", stage_for("login"))
            return False
        self._report(
            "captcha_solved", f"login len={len(captcha_token)}", stage_for("login")
        )
        self._prewarm(
            "before login POST"
        )  # the solve above just idled the pool for 10-40s

        login_url = f"{BASE_URL}/VistosOnline/login"
        login_data = {
            "username": username,
            "password": password,
            "language": self.language,
            "rgpd": "Y",
            "captchaResponse": captcha_token,
        }
        # HAR evidence (2026-08-20 successful browser login): every other state-changing
        # POST in this flow sets Origin — /login was the one spot missing it.
        headers = {**AJAX_HEADERS, "Origin": BASE_URL, "Referer": login_page_url}

        self._report("login_submitted", None, stage_for("login"))
        resp = None
        for login_try in range(3):
            if captcha_solved_at and (time.time() - captcha_solved_at) > 110:
                logger.warning("[Step 2] Token too old — re-solving...")
                captcha_token = None
                if self.capsolver_key:
                    captcha_token = await solve_captcha(
                        self.capsolver_key,
                        "capsolver",
                        action="LOGIN_EVISA",
                        website_url=f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}",
                        proxy=self.proxy,
                    )
                if not captcha_token:
                    for key in self.anticaptcha_keys:
                        captcha_token = await solve_captcha(
                            key,
                            "anticaptcha",
                            action="LOGIN_EVISA",
                            website_url=f"{BASE_URL}/VistosOnline/Authentication.jsp?language={self.language}",
                            proxy=self.proxy,
                        )
                        if captcha_token:
                            break
                if not captcha_token:
                    logger.error("[Step 2] Could not re-solve CAPTCHA")
                    self._report("captcha_failed", "login re-solve", stage_for("login"))
                    return False
                captcha_solved_at = time.time()
                login_data["captchaResponse"] = captcha_token

            try:
                resp = self.session.post(login_url, data=login_data, headers=headers)
                break
            except (
                httpx.ReadTimeout,
                curl_exceptions.ReadTimeout,
                curl_exceptions.Timeout,
            ):
                logger.warning(
                    f"[Step 2] Login POST timed out (attempt {login_try + 1}/3)"
                )
                if login_try < 2:
                    await asyncio.sleep(3)
                continue
            except (
                httpx.ConnectError,
                httpx.ProxyError,
                curl_exceptions.ConnectionError,
                curl_exceptions.ProxyError,
                curl_exceptions.CurlError,
            ) as e:
                logger.warning(f"[Step 2] Connection error: {e}")
                handle_proxy_exception(self, e, "Step 2")
                self._report(
                    "login_failed",
                    f"connect error: {type(e).__name__}",
                    stage_for("login"),
                )
                return False

        if resp is None:
            logger.error("[Step 2] Login POST timed out after 3 attempts")
            self._report("login_failed", "timeout after 3 attempts", stage_for("login"))
            return False

        # Bot-detection deny check BEFORE status/JSON handling. A BD redirect can land on a
        # 200 page, in which case the JSON parse below fails and the run is misfiled as
        # "non-json response" rather than as a block — which is how a fingerprint problem
        # would masquerade as a credential problem in the stats.
        blocked = block_reason(resp)
        if blocked:
            # NOT a proxy verdict — do not report proxy health here. The origin serves the
            # same BD_problm.jsp 403 to an unproxied request from a clean machine, so it is a
            # judgement on request shape (fingerprint/headers/session), not on the exit IP.
            # report_proxy_health's own contract forbids calling it for a site rejection, and
            # Proxy.healthy is a permanent latch only a human can clear — so doing it here was
            # irreversibly retiring innocent rows on every WAF mood swing.
            # The proxy is not at fault, but it IS spent: every observed bd-block is followed
            # by the WAF dropping that exit IP's TLS handshakes outright, so the next attempt
            # down the same proxy fails on connect and burns a retry proving it. Retire it from
            # the local pool so the retry starts from a clean IP.
            logger.error(
                f"[Step 2] Bot-detection block ({blocked}) — retiring this exit IP"
            )
            pid = (self.proxy or {}).get("id", "")
            if pid.startswith("file:"):
                # BD-BLOCK BENCH TIME: bd-blocks são stress do site, não proxy morta.
                # Usar bench time mais curto (BD_BLOCK_BENCH_SECONDS) para voltar mais rápido.
                bench_time = (
                    BD_BLOCK_BENCH_SECONDS
                    if BD_BLOCK_BENCH_SECONDS > 0
                    else PROXY_BENCH_SECONDS
                )
                _FILE_BENCH[pid] = time.time()
                logger.warning(
                    f"[Proxy] {pid} benched after bd-block "
                    f"for {bench_time:.0f}s (site stress, não proxy morta)"
                )
            # Circuit breaker: registra o bloqueio (com a saída) para detectar
            # o padrão 'site recusando globalmente' e parar de queimar captcha.
            note_bd_block(pid)
            self._report(
                "login_failed", f"bd-block: {blocked}"[:120], stage_for("login")
            )
            return False

        if resp.status_code != 200:
            logger.error(f"[Step 2] Login HTTP error: {resp.status_code}")
            self._report("login_failed", f"http {resp.status_code}", stage_for("login"))
            return False

        try:
            result = resp.json()
        except Exception:
            logger.error(f"[Step 2] Login response not JSON: {resp.text[:200]}")
            self._report("login_failed", "non-json response", stage_for("login"))
            return False

        logger.debug(f"[Step 2] Full login response: {result}")
        if result.get("type") == "success":
            logger.info(f"[Step 2] Login successful! {result.get('description', '')}")
            logger.debug(
                f"[Step 2] Session cookies after login: {dict(self.session.cookies)}"
            )
            self._report_proxy_health(True)
            self._report(
                "login_success", result.get("description", ""), stage_for("login")
            )
            await self._human_delay(1.0, 2.0)
            # PATCH (HAR evidence): the /login XHR alone does NOT promote the session into
            # authenticated /VistosOnline/* scope. Fire the nav-style POST the real browser
            # does, then follow its 302 — without this, everything downstream runs unauth.
            try:
                nav_headers = {
                    "Origin": BASE_URL,
                    "Referer": login_page_url,
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-origin",
                    "Sec-Fetch-User": "?1",
                    "Upgrade-Insecure-Requests": "1",
                    "User-Agent": self.session.headers.get("User-Agent", ""),
                }
                nav_resp = self.session.post(
                    f"{BASE_URL}/VistosOnline/Authentication.jsp",
                    data="lang=ENG&lang=PT",
                    headers=nav_headers,
                    allow_redirects=False,
                )
                logger.info(
                    f"[Step 2] Authentication.jsp nav POST -> {nav_resp.status_code}"
                )
                self.session.get(
                    f"{BASE_URL}/VistosOnline/",
                    headers={"Referer": nav_headers["Referer"]},
                )
            except Exception as e:
                logger.warning(
                    f"[Step 2] Authentication.jsp nav POST failed (non-fatal): {e}"
                )
            return True
        else:
            error_type = result.get("type", "unknown")
            error_desc = result.get("description", "Unknown error")
            logger.error(f"[Step 2] Login failed: [{error_type}] {error_desc}")
            self._report(
                "login_failed", f"[{error_type}] {error_desc}"[:200], stage_for("login")
            )
            if error_type.lower() in ("recaptchaerror", "recaptcha_error"):
                # DIA-D P10: reCAPTCHA bloqueou o login → conta como tentativa falhada
                try:
                    if dia_d_kit:
                        dia_d_kit.record_login_attempt(False)
                except Exception:
                    pass
                raise CaptchaBlockedError(f"Account reCAPTCHA blocked: {error_desc}")
            if error_type.lower() == "rgpderror":
                # The site's own AjaxSucceeded() answers this by opening the consent popup and
                # having the user tick #loginCheckbox1/2 before re-submitting. We already post
                # rgpd=Y (which is what that popup ultimately sends), so seeing this means the
                # server wants consent recorded against THIS account specifically — call it out
                # instead of burying it in the generic failure counter.
                logger.error(
                    "[Step 2] Server demands RGPD consent for this account — the posted "
                    "rgpd=Y was not accepted; this account needs its consent popup "
                    "completed once in a real browser"
                )
                self._report(
                    "login_failed", "rgpd-consent-required", stage_for("login")
                )
            if error_type.lower() == "secblock":
                logger.error(
                    f"[Step 2] Account security-blocked by the site: {error_desc}"
                )
                self._report(
                    "login_failed", f"secblock: {error_desc}"[:150], stage_for("login")
                )
            return False

    # =========================================================================
    # STEP 2.5 (optional): Edit profile for fresh accounts
    # =========================================================================
    def _do_fingerprint_check(self, page_html: str, page_url: str):
        # The payload below is a fabrication, and comparing it to a real one from a session that
        # DID receive slots shows how far off it is:
        #     real : keys {t, fgp, fgpd}, t = 44 chars decoding to a valid 32-byte "Salted__"
        #            blob, fgp = 11,096 chars (the actual AES-encrypted browser fingerprint)
        #     ours : keys {t, fgp},       t = 22 chars that do not even base64-decode,
        #            fgp = 22 chars, fgpd missing entirely
        # This is the site's bot-detection channel and we fire it immediately before /slots. The
        # server answers 200 either way, so it looked harmless — but an obviously synthetic
        # fingerprint is worse than none, and a soft deny (200 with an empty calendar) is exactly
        # what a failed score would look like. Off by default; FAKE_FINGERPRINT=1 restores it.
        if not FAKE_FINGERPRINT:
            logger.debug(
                "[FP] Skipping the fabricated getTables beacon (FAKE_FINGERPRINT=0)"
            )
            return

        try:
            import hashlib, base64, secrets as _secrets

            url_seed = _secrets.token_hex(16)
            url_hash = hashlib.md5(f"{page_url}{url_seed}".encode()).hexdigest()
            tables_url = f"{BASE_URL}/VistosOnline/js/jquery.getTables/{url_hash}"

            # Read the jar directly rather than dict(self.session.cookies): the dict view
            # raises CookieConflict when two entries share a name across different
            # (domain, path) keys, and this whole function is wrapped in a bare except that
            # only logs — so any such conflict silently skips the beacon entirely. Sorting
            # the (name, value) pairs keeps the digest stable regardless of jar ordering.
            session_cookies = {}
            for _ck in self.session.cookies.jar:
                session_cookies.setdefault(_ck.name, _ck.value)
            cookie_str = json.dumps(session_cookies, sort_keys=True)
            fgp_seed = hashlib.sha256(cookie_str.encode()).digest()[:8]
            fgp_payload = base64.b64encode(fgp_seed).decode()
            t_seed = hashlib.sha256(f"{page_url}{url_seed}".encode()).digest()[:8]
            t_payload = base64.b64encode(t_seed).decode()

            tables_payload = {
                "t": f"U2FsdGVkX1{t_payload}",
                "fgp": f"U2FsdGVkX1{fgp_payload}",
            }

            logger.debug(f"[FP] POST {url_hash} (getTables validation)")
            tables_resp = self.session.post(
                tables_url,
                json=tables_payload,
                headers={
                    "Accept": "*/*",
                    "Content-Type": "application/json",
                    "Referer": page_url,
                    "Sec-Fetch-Dest": "empty",
                    "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Site": "same-origin",
                },
            )
            if tables_resp.status_code == 200:
                logger.debug(f"[FP] getTables success ({tables_resp.status_code})")
            else:
                logger.warning(f"[FP] getTables returned {tables_resp.status_code}")
        except Exception as e:
            logger.warning(f"[FP] Error: {e}")

    # =========================================================================
    # STEP 3 (HTTP FALLBACK): Walk the QuestNextQuestion chain over curl_cffi.
    # Only used when the browser-based questionário fails (server stress).
    # =========================================================================
    async def step_questionnaire(self) -> bool:
        """HTTP fallback for the questionário: walk the /QuestNextQuestion chain over
        curl_cffi exactly as the page's own goNext() does — a GET carrying the answer plus the
        running nacionalidade/pais_residencia/tipo_passaporte — and follow each response's
        hidden cb_next_<qid> to the next question until a response carries a real tipo_visto.
        Returns True only once that visa product has been read into self._quest_hidden."""
        import html as _html

        logger.info("[Step 3-fallback] Walking QuestNextQuestion chain via HTTP...")
        chain_url = f"{BASE_URL}/VistosOnline/QuestNextQuestion"
        answers = {
            "21": self.country_of_residence,
            "2": "01", "3": "SCH", "22": "N",
            "5": "O", "6": "10", "16": "FAM_N", "17": "FAM_N",
        }
        headers = {**QUEST_HEADERS, "Referer": f"{BASE_URL}/VistosOnline/Questionario"}
        nacionalidade, pais_residencia, tipo_passaporte = self.nationality, "", ""

        def attr_of(body: str, el_id: str, attr: str = "value") -> Optional[str]:
            tag = re.search(rf'<[^>]*\bid=["\']{re.escape(el_id)}["\'][^>]*>', body)
            if not tag:
                return None
            m = re.search(rf'\b{attr}=["\']([^"\']*)["\']', tag.group(0))
            return _html.unescape(m.group(1)) if m else None

        qid, answered = "21", []
        for _ in range(12):
            value = answers.get(qid)
            if value is None:
                logger.warning(f"[Step 3-fallback] No configured answer for Q{qid} — giving up")
                return False
            # goNext() updates these form fields before sending, so the request carries the
            # answer that was just given.
            if qid == "1":
                nacionalidade = value
            elif qid == "21":
                pais_residencia = value
            elif qid == "2":
                tipo_passaporte = value
            params = {
                "id_pergunta": qid, "valor": value, "lang": self.language,
                "nacionalidade": nacionalidade, "pais_residencia": pais_residencia,
                "tipo_passaporte": tipo_passaporte,
            }
            try:
                resp = self.session.get(chain_url, params=params, headers=headers, timeout=30)
            except TRANSPORT_ERRORS as exc:
                logger.warning(
                    f"[Step 3-fallback] Transport error on Q{qid}: {type(exc).__name__}"
                )
                return False
            if resp.status_code != 200:
                logger.warning(f"[Step 3-fallback] Q{qid}={value} -> HTTP {resp.status_code}")
                return False
            answered.append(qid)
            body = resp.text
            tipo = attr_of(body, "tipo_visto")
            if tipo and tipo != "XX":
                for field in ("tipo_visto", "tipo_visto_desc", "class_visto",
                              "cod_estada", "id_visto_doc"):
                    v = attr_of(body, field)
                    if v:
                        self._quest_hidden[field] = v
                logger.info(
                    f"[Step 3-fallback] Questionário complete via HTTP — answered {answered}, "
                    f"visa product {self._quest_hidden}"
                )
                return True
            nxt = attr_of(body, f"cb_next_{qid}")
            if not nxt:
                logger.warning(
                    f"[Step 3-fallback] Q{qid}={value} answered with neither a next question "
                    f"nor a visa type: {body[:200]!r}"
                )
                return False
            logger.info(f"[Step 3-fallback] Q{qid} = {value} -> next Q{nxt}")
            qid = nxt
            await self._human_delay(0.3, 0.8)
        logger.warning(f"[Step 3-fallback] Chain did not finish after {answered}")
        return False

    # =========================================================================
    # STEP 5: Fill and submit visa application form (multipart/form-data)
    # =========================================================================
    async def _handle_existing_application(self):
        """FIX (2026-10-26 20:13): caminho para contas que JÁ TÊM pedido registado.

        O alert 'A valid record has been found / Este requerente já tem um pedido'
        bloqueia o Questionario (o site redireciona para a home). Este método consulta
        /Pedidos e decide:
          - pedido com agendamento futuro -> (True, {appointment: data})
          - pedido SEM agendamento -> tenta abrir /Agendamento direto para o Schedule
        Returns (bool, dict) — bool = o caso foi resolvido de forma definitiva.
        """
        import re as _re

        try:
            r = self.session.get(f"{BASE_URL}/VistosOnline/Pedidos", timeout=40)
            if r.status_code != 200:
                return False, {"reason": f"pedidos-http-{r.status_code}"}
            m = _re.search(r"verAgendamento\((\d+)\);", r.text)
            sched = _re.search(r'title="Change schedule ([0-9-]+)"', r.text)
            if not m:
                return False, {"reason": "no-application-row"}
            pedido_id = m.group(1)
            if sched:
                logger.warning(
                    f"[Step 4/5] Pedido {pedido_id} JÁ TEM agendamento: {sched.group(1)}"
                )
                return True, {
                    "appointment": sched.group(1),
                    "pedido": pedido_id,
                }
            # Pedido existe mas sem schedule — abrir o Agendamento dele (Schedule.jsp)
            token_m = _re.search(
                r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', r.text
            )
            r2 = self.session.post(
                f"{BASE_URL}/VistosOnline/Agendamento",
                data={
                    "num_form_web": pedido_id,
                    "copia_pedido": "",
                    "__RequestVerificationToken": token_m.group(1) if token_m else "",
                },
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": f"{BASE_URL}/VistosOnline/Pedidos",
                },
                timeout=40,
            )
            landed_schedule = r2.status_code == 200 and "Schedule" in r2.text
            logger.warning(
                f"[Step 4/5] Pedido {pedido_id} sem agendamento — /Agendamento -> "
                f"{r2.status_code} (Schedule acessível: {landed_schedule})"
            )
            if landed_schedule:
                # Sincronizar cookies do session (o POST atualizou o app-state) e seguir:
                # o chamador continua para o slot-watch com o session atual.
                self._schedule_html = r2.text
                return True, {"pedido": pedido_id, "schedule_opened": True}
            return False, {"reason": f"agendamento-http-{r2.status_code}"}
        except Exception as exc:
            logger.error(
                f"[Step 4/5] _handle_existing_application: {type(exc).__name__}: {exc}"
            )
            return False, {"reason": f"exception-{type(exc).__name__}"}

    async def step_fill_formulario(self) -> bool:
        """Formulario -> ScheduleController, real-browser leg (see module docstring for why:
        a pure-HTTP submission here always gets redirected to BD_problm.jsp). Drives the same
        Questionario->Formulario->ScheduleController sequence a real user's browser does,
        inside a real (headless) Chromium tab handed this session's own cookies, then syncs
        the resulting session state back into self.session for the httpx-based steps after."""
        logger.info("[Step 4/5] Formulario (real-browser leg)...")

        # Exactly the body #btnContinue POSTs to Formulario?copy=true (field names, order and
        # copia_pedido="" captured from a live run 2026-11-28) — used by QUEST_DIRECT_POST.
        quest_submit_fields = {
            "lang": self.language,
            "nacionalidade": self.nationality,
            "pais_residencia": self.country_of_residence,
            "tipo_passaporte": "01",
            "copia_pedido": "",
            "cb_pais_residencia": self.country_of_residence,
            "cb_tipo_passaporte": "01",
            "cb_qt_dias": "SCH",
            "cb_trab_sazonal": "O",
            "cb_motivo_estada_sch": "10",
            "cb_viaja_reune_turismo": "FAM_N",
            "tipo_visto": self._quest_hidden.get("tipo_visto", "C"),
            "tipo_visto_desc": self._quest_hidden.get(
                "tipo_visto_desc", "VISTO DE CURTA DURAÇÃO"
            ),
            "class_visto": self._quest_hidden.get("class_visto", "SCH"),
            "cod_estada": self._quest_hidden.get("cod_estada", "10"),
            "id_visto_doc": self._quest_hidden.get("id_visto_doc", "36"),
        }
        if self.country_of_residence == "FRA":
            quest_submit_fields["cb_question_22"] = "N"

        mapping_path = os.path.join(WORKING_DIR, "second_form_mapping_2.json")
        if not os.path.exists(mapping_path):
            logger.error("[Step 4/5] second_form_mapping_2.json not found")
            self._report(
                "formulario_submit", "mapping file missing", stage_for("formulario")
            )
            return False
        with open(mapping_path, "r", encoding="utf-8") as f:
            mapping_data = json.load(f)

        file_field_names = {"foto", "file1", "file2", "file3", "file4"}
        form_fields = {}
        # FIX (2026-10-28): guardar para re-preenchimento durante hold mode.
        # Se a sessão do formulário expirar, o bot re-preenche sem re-login.
        self._quest_submit_fields = quest_submit_fields
        for key, cfg in mapping_data.items():
            if not isinstance(cfg, list) or len(cfg) < 2:
                continue
            name, value = cfg[0], cfg[1]
            if name in file_field_names:
                continue
            form_fields[name] = str(value) if value is not None else ""
        form_fields["f0sf1"] = self.consular_post_id
        form_fields["f30"] = self.intended_date.replace("-", "/")
        try:
            date_parts = self.intended_date.replace("-", "/").split("/")
            arrival = datetime(
                int(date_parts[0]), int(date_parts[1]), int(date_parts[2])
            )
            departure = arrival + timedelta(days=self.duration_of_stay)
            form_fields["f31"] = departure.strftime("%Y/%m/%d")
        except Exception:
            logger.debug('[silent] form_fields["f31"] = departure.strftime("%Y/%m/%d") :: Exception')
        # FIX (2026-11-05, portado do v3_fix): f25 + RGPDAccepted no payload do POST.
        # O HTML traz <input type="hidden" name="f25" value="8"> como default e
        # calcularDuracaoEValidar() (onchange do f31) é quem o recalcula a partir de
        # f30-f31. Contar com o onchange é frágil — se a validação JS limpar f31,
        # f25 segue com o default errado (8 em vez de duration_of_stay). Definir
        # aqui garante consistência; a verificação pós-preenchimento no Step 4/5
        # (abaixo) re-injeta se algo limpar de novo e alimenta a telemetria f25.
        form_fields["f25"] = str(self.duration_of_stay)
        # RGPDAccepted: o fluxo manual abre o popup de privacidade (previstoMsg) que
        # define RGPDAccepted="Y" antes do submit. Bypassar o popup sem definir este
        # campo pode fazer o servidor rejeitar silenciosamente a submissão.
        form_fields["RGPDAccepted"] = "Y"
        # Identity comes from the claimed account, not from the template. second_form_mapping_2.json
        # hardcodes one applicant (passport TRV187956, surname MARTINS), so every account was
        # submitting the SAME travel document — and this site keys an applicant on the document,
        # not on the login. Once any application existed under that number, every later submission
        # was refused with "Este requerente já tem um pedido registado com agendamento futuro",
        # the server re-rendered the form at a .../ScheduleController URL, and /slots then had no
        # application to answer for. The dashboard has carried a real per-account passportNo all
        # along; it was simply never read.
        identity = {
            "f14": self.account.get(
                "passportNo"
            ),  # passport number — the applicant's identity
            "f1": self.account.get("lastName"),  # surname
            "f3": self.account.get("firstName"),  # first name
            "f0": self.account.get("email"),  # applicant email
        }
        used, defaulted = {}, []
        for field, value in identity.items():
            if value:
                form_fields[field] = str(value)
                used[field] = str(value)
            else:
                defaulted.append(field)
        logger.info(
            f"[Step 4/5] Applicant identity from account: {used}"
            + (f" | template fallback for {defaulted}" if defaulted else "")
        )
        if not self.account.get("passportNo"):
            logger.error(
                "[Step 4/5] Account has no passportNo — falling back to the shared template "
                "document, which this site will reject as an existing applicant."
            )

        form_fields["pais_residencia"] = self.country_of_residence
        if RESIDENCE_ADDRESS:
            # Keep the address consistent with pais_residencia. A form declaring residence in
            # France while giving a Cape Verde address is the kind of internal contradiction a
            # reviewer (or a validator) notices.
            form_fields["f45"] = RESIDENCE_ADDRESS
        form_fields["tipo_visto"] = self._quest_hidden.get("tipo_visto", "C")
        form_fields["tipo_visto_desc"] = self._quest_hidden.get(
            "tipo_visto_desc", "VISTO DE CURTA DURAÇÃO"
        )
        form_fields["class_visto"] = self._quest_hidden.get("class_visto", "SCH")
        form_fields["cod_estada"] = self._quest_hidden.get("cod_estada", "10")
        form_fields["id_visto_doc"] = self._quest_hidden.get("id_visto_doc", "36")
        form_fields["tipo_passaporte"] = "01"
        form_fields["nacionalidade"] = self.nationality

        # REUSE_LOGIN_BROWSER: continue in the real-Chrome session the login just validated
        # instead of a fresh context with copied cookies (which has to re-pass the bot wall
        # from scratch and produced "Duplicate cookies after handoff" errors).
        reuse_login = (
            getattr(self, "_login_context", None) is not None
            and getattr(self, "_login_page", None) is not None
        )
        if reuse_login:
            logger.info("[Step 4/5] Reusing the logged-in browser (no new context, no cookie handoff)")
        else:
            try:
                browser = await _get_shared_browser()
            except Exception as e:
                logger.error(f"[Step 4/5] Failed to launch Playwright browser: {e}")
                self._report(
                    "formulario_submit",
                    json.dumps({"ok": False, "reason": "playwright-launch-failed"}),
                    stage_for("formulario"),
                )
                return False

        proxy_cfg = None
        if self.proxy and self.proxy.get("ip") and self.proxy.get("port"):
            proxy_cfg = {"server": f"http://{self.proxy['ip']}:{self.proxy['port']}"}
            if self.proxy.get("username"):
                proxy_cfg["username"] = self.proxy["username"]
                proxy_cfg["password"] = self.proxy.get("password") or ""

        # No user_agent override. Playwright's option rewrites the UA string but does NOT
        # regenerate the Sec-CH-UA client hints, so claiming Chrome/139 out of a Chromium 147
        # binary shipped every request with a UA and a set of client hints that disagree — a
        # contradiction no real browser produces, to the one origin whose risk assessment decides
        # whether /slots answers. Let Chromium describe itself. Same reason for viewport=None:
        # a pinned 1366x768 that does not match the real window is another free signal.
        if reuse_login:
            context = self._login_context
        else:
            context = await browser.new_context(
                locale="en-US",
                viewport=None,
                proxy=proxy_cfg,
            )
        try:
            if reuse_login:
                page = self._login_page
            else:
                await stealth_async(context)

                cookie_objs = [
                    {
                        "name": name,
                        "value": value,
                        "domain": "pedidodevistos.mne.gov.pt",
                        "path": "/",
                    }
                    for name, value in dict(self.session.cookies).items()
                ]
                await context.add_cookies(cookie_objs)

                # BROWSER MILITAR (2026-11-05, portado do v3): route interception
                # (imagens/fontes/media/analytics) + init script de CSS leve, ao nível
                # do contexto — cobre todas as páginas criadas a partir daqui. Tem de
                # correr ANTES de context.new_page() para o init script valer também
                # para a página principal. Non-fatal: se o route falhar (CDP, teardown),
                # a sessão continua no modo normal.
                if BROWSER_MILITAR:
                    try:
                        await self._setup_lightweight_browser(context)
                    except Exception as _mil_exc:
                        logger.warning(
                            f"[LightBrowser] setup no contexto principal falhou (non-fatal): "
                            f"{type(_mil_exc).__name__}: {_mil_exc}"
                        )

                page = await context.new_page()

            # Record every request this page makes. The successful capture fired a genuine
            # getTables beacon from Schedule.jsp carrying an 11,096-char fingerprint; our session
            # fires none at all, and no capture we hold contains the script that builds it. So the
            # question is whether the site even serves us that machinery — this answers it.
            self._page_requests = []

            def _log_req(req):
                try:
                    if "pedidodevistos" in req.url or "getTables" in req.url:
                        self._page_requests.append(
                            (req.method, req.url.split("/VistosOnline")[-1][:110])
                        )
                except Exception:
                    logger.debug('[silent] ) :: Exception')

            page.on("request", _log_req)

            # The request firing is not the signal that matters — the server's ANSWER is. A
            # partner implementation built from a real successful-booking HAR treats
            # {"success":"true"} coming back from getTables as the WAF handshake that has to
            # land before /slots or /SubmeterVistoCriaPDF will return anything real. Watch the
            # response, not just the request.
            self._tables_ok = False

            async def _log_getTables_resp(resp):
                if "getTables" not in resp.url:
                    return
                # Read the body defensively but LOUDLY: a swallowed failure here is
                # indistinguishable from a rejected handshake, and that difference is the whole
                # question. Report the status even when the body cannot be retrieved.
                try:
                    body = await resp.text()
                except Exception as exc:
                    logger.warning(
                        f"[Step 4/5] getTables answered {resp.status} but its body was "
                        f"unreadable ({type(exc).__name__}: {exc}) — success UNKNOWN"
                    )
                    return
                ok = '"success":"true"' in body or '"success": "true"' in body
                if ok:
                    self._tables_ok = True
                logger.info(
                    f"[Step 4/5] getTables answered {resp.status} success={ok} "
                    f"len={len(body)} body={body[:200]!r}"
                )

            page.on("response", _log_getTables_resp)
            alert_count = 0
            dialog_complete = asyncio.Event()

            async def handle_dialog(dialog):
                nonlocal alert_count
                alert_count += 1
                logger.debug(
                    f"[Step 4/5] Dialog #{alert_count}: {dialog.type} {dialog.message[:150]!r}"
                )
                # FIX (2026-10-26 20:13): 'A valid record has been found for this applicant.
                # You can insert new 5 days after the previous application.' / 'Este requerente
                # já tem um pedido registado...' — a conta JÁ TEM pedido; o site REDIRECIONA
                # para a home e o Questionario nunca revela os selects. Marcar para o fluxo
                # abaixo desviar para o caminho 'pedido existente' (Pedidos -> Agendamento).
                msg = dialog.message or ""
                if (
                    "valid record" in msg.lower()
                    or "já tem um pedido" in msg.lower()
                    or "ja tem um pedido" in msg.lower()
                ):
                    self._existing_record_alert = True
                    logger.warning(
                        "[Step 4/5] Conta já tem pedido registado — o site redireciona; "
                        "o fluxo vai desviar para Pedidos/Agendamento"
                    )
                await dialog.accept()
                if alert_count >= 2:
                    dialog_complete.set()

            self._existing_record_alert = False
            page.on("dialog", handle_dialog)

            quest_page_url = f"{BASE_URL}/VistosOnline/Questionario"

            # A cold GET straight to Formulario (with or without a Referer) always lands on a
            # different "voltar()" app-state page — the real flow never GETs it. Questionario's
            # own page does a native <form method=POST> submit (confirmed via this HAR's own
            # GA4 telemetry: en=form_submit, ep.form_id=questForm, ep.form_destination=.../
            # Formulario). Replicate for real: load the real Questionario page (a normal GET),
            # then inject+submit a hidden form — a genuine top-level POST navigation with
            # correct Referer/Origin set by the browser itself, and (critically) this is what
            # lets bs_datefuncs.js fire a REAL getTables fingerprint the server actually trusts.
            # (O page.goto foi movido para dentro de _navigate_questionario — faz retry em
            # server flaps. Não duplicar aqui.)

            # --- PAGE-LEVEL RECOVERY LOOP (v4 fusion — portado do Code B) -------------------------------
            # On "dias de agendamento" the origin flaps (up ~50s / down / up ~90s / down,
            # repeating). The per-question HAMMER re-fires goNext() up to HAMMER_RETRIES times
            # IN THE SAME PAGE, but when the server is genuinely DOWN every XHR returns 5xx or
            # aborts and HAMMER exhausts on the next question. Instead of aborting the whole run
            # (which costs 2 captchas + a fresh login to retry), we RELOAD the Questionario page
            # — the reload itself retries through the server's down phase via
            # _navigate_questionario — and restart the questionnaire from Q1. The answers are
            # deterministic, so re-answering from scratch is safe. Repeat up to
            # QUEST_PAGE_RETRIES times before declaring the run unrecoverable.
            answered: List[str] = []
            quest_completed = False
            # QUEST_DIRECT_POST: tried once per run. Not in hold mode (that deliberately waits
            # on the Questionario page) and not for FRA residence (it adds a question whose
            # submitted field name was never captured).
            quest_direct = False
            quest_direct_allowed = (
                QUEST_DIRECT_POST
                and self.country_of_residence != "FRA"
                and not _follower_quest_hold_enabled(self.account)
            )
            for quest_attempt in range(1, QUEST_PAGE_RETRIES + 1):
                # Load (or reload) the Questionario page with retry+backoff through server flaps.
                loaded = await self._navigate_questionario(
                    page, quest_page_url,
                    attempt_label=f"page-attempt-{quest_attempt}/{QUEST_PAGE_RETRIES}",
                )
                # FIX (2026-11-26, confirmed live — logs/api_bot.log, norberta71988,
                # 2026-11-26 13:39-13:40): this check USED to sit only in the `loaded`
                # branch below, but an existing-application alert means
                # _navigate_questionario's form-check ALWAYS comes back False (see its own
                # FIX) — so the `if not loaded: ... continue` right after this used to skip
                # this check completely, every single time, burning all QUEST_PAGE_RETRIES
                # reloading a page that will never show the form instead of ever calling
                # _handle_existing_application(). Check it FIRST, before `loaded` is even
                # consulted, so it fires on attempt 1 instead of never.
                if self._existing_record_alert:
                    logger.warning(
                        "[Step 4/5] Alert de pedido existente recebido — consultando Pedidos"
                    )
                    ok_existing, detail_existing = await self._handle_existing_application()
                    if ok_existing:
                        self._report(
                            "formulario_submit",
                            json.dumps(
                                {
                                    "ok": True,
                                    "path": "existing-application",
                                    **detail_existing,
                                }
                            ),
                            stage_for("formulario"),
                        )
                        # A conta já está servida: relatar como concluída para o fluxo de cima.
                        raise AlreadyBookedError(
                            "existing application with appointment "
                            f"({json.dumps(detail_existing)[:200]})"
                        )
                    # Não conseguiu decidir pelo caminho alternativo — segue o fluxo normal.
                    # Reset the flag so a genuinely NEW alert on a later reload is detected
                    # fresh, rather than this stale True being misread as still-current.
                    logger.warning(
                        "[Step 4/5] Caminho 'pedido existente' não resolveu "
                        f"({detail_existing}) — seguindo o fluxo normal do questionário"
                    )
                    self._existing_record_alert = False

                if not loaded:
                    logger.error(f"[Step 4/5] Questionario page would not load after "
                                 f"{QUEST_RELOAD_RETRIES} reload attempts (server down for the "
                                 f"entire window?) — page-level attempt "
                                 f"{quest_attempt}/{QUEST_PAGE_RETRIES} failed")
                    self._report(
                        "quest_page_retry",
                        json.dumps({
                            "attempt": quest_attempt, "max": QUEST_PAGE_RETRIES,
                            "status": "page-load-failed",
                        }),
                        stage_for("formulario"),
                    )
                    if quest_attempt < QUEST_PAGE_RETRIES:
                        wait = min(QUEST_PAGE_RETRY_BACKOFF_MAX,
                                   QUEST_PAGE_RETRY_BACKOFF_BASE * (2 ** (quest_attempt - 1)))
                        logger.info(f"[Step 4/5] Backing off {wait:.0f}s before next "
                                    f"page-level attempt (riding out the down phase)")
                        await asyncio.sleep(wait)
                    continue

                if quest_direct_allowed:
                    quest_direct_allowed = False  # one shot; later attempts walk the chain
                    if await self._submit_questionario_direct(page, quest_submit_fields):
                        quest_direct = True
                        quest_completed = True
                        answered = ["direct-post"]
                        break
                    # The page is now wherever the failed POST left it — reload the
                    # Questionario before walking the dropdowns.
                    if not await self._navigate_questionario(
                        page, quest_page_url, attempt_label="after-direct-post"
                    ):
                        continue

                # Drive the questionnaire dropdowns in-page with per-question HAMMER.
                status, info = await self._fill_questionnaire_in_page(page)
                if status == "done":
                    answered = info.get("answered", [])
                    logger.info(f"[Step 4/5] Questionario completed on page-level attempt "
                                f"{quest_attempt}/{QUEST_PAGE_RETRIES} — answered: {answered}")
                    quest_completed = True
                    break
                if status == "unknown_question":
                    # A question we have no configured answer for — reloading won't help,
                    # this is a configuration gap, not a server flap. Bail out so the
                    # outer retry moves to a different account/proxy.
                    logger.error(f"[Step 4/5] Questionario hit an unknown question "
                                 f"Q{info.get('qid')} for residence "
                                 f"{self.country_of_residence} — not retryable")
                    self._report(
                        "formulario_submit",
                        json.dumps(
                            {"ok": False, "reason": "unknown-question",
                             "qid": info.get("qid")}
                        ),
                        stage_for("formulario"),
                    )
                    return False
                # status == 'stalled' or 'btncontinue_timeout' — the server flapped under us.
                # Reload the Questionario page and restart the questionnaire from Q1.
                stall_detail = ""
                if status == "stalled":
                    stall_detail = (f" (HAMMER exhausted on Q{info.get('qid')}="
                                    f"{info.get('value')} after {HAMMER_RETRIES} in-page retries)")
                logger.warning(f"[Step 4/5] Questionario {status} on page-level attempt "
                               f"{quest_attempt}/{QUEST_PAGE_RETRIES}{stall_detail} — "
                               f"reloading page and restarting questionnaire from Q1 to ride "
                               f"out the server instability")
                self._report(
                    "quest_page_retry",
                    json.dumps({
                        "attempt": quest_attempt, "max": QUEST_PAGE_RETRIES,
                        "status": status, "qid": info.get("qid"),
                        "value": info.get("value"),
                        "answered_so_far": info.get("answered", []),
                    }),
                    stage_for("formulario"),
                )
                if quest_attempt < QUEST_PAGE_RETRIES:
                    wait = min(QUEST_PAGE_RETRY_BACKOFF_MAX,
                               QUEST_PAGE_RETRY_BACKOFF_BASE * (2 ** (quest_attempt - 1)))
                    logger.info(f"[Step 4/5] Backing off {wait:.0f}s before reloading "
                                f"Questionario (catching the next 'up' window)")
                    await asyncio.sleep(wait)

            if not quest_completed:
                # STRESS FALLBACK: Browser-based questionário falhou (server stress/congestion).
                # Fall back to HTTP API (step_questionnaire) — this uses curl_cffi to walk
                # the QuestNextQuestion chain via HTTP, bypassing the frozen browser entirely.
                logger.warning(f"[Step 4/5] Browser questionário failed after "
                               f"{QUEST_PAGE_RETRIES} attempts — falling back to HTTP API "
                               f"(step_questionnaire) to survive server stress")
                self._report(
                    "quest_page_retry",
                    json.dumps({
                        "attempt": QUEST_PAGE_RETRIES, "status": "falling-back-to-http",
                    }),
                    stage_for("formulario"),
                )
                try:
                    if not await self.step_questionnaire():
                        logger.error(f"[Step 4/5] HTTP fallback questionário also failed — "
                                     f"aborting this run")
                        self._report(
                            "formulario_submit",
                            json.dumps({
                                "ok": False, "reason": "quest-http-fallback-failed",
                                "attempts": QUEST_PAGE_RETRIES,
                            }),
                            stage_for("formulario"),
                        )
                        return False
                    logger.info(f"[Step 4/5] HTTP fallback questionário SUCCEEDED — "
                                f"visa type determined: {self._quest_hidden}")
                    quest_completed = True
                    answered = ["http-fallback"]
                    # The browser page never finished its own chain, so its #btnContinue is
                    # hidden — carry the answers into the Formulario with the direct submit
                    # (fresh Questionario load, then a real click on the page's own button).
                    for k in ("tipo_visto", "tipo_visto_desc", "class_visto",
                              "cod_estada", "id_visto_doc"):
                        if self._quest_hidden.get(k):
                            quest_submit_fields[k] = self._quest_hidden[k]
                    if (
                        await self._navigate_questionario(
                            page, quest_page_url, attempt_label="after-http-fallback"
                        )
                        and await self._submit_questionario_direct(page, quest_submit_fields)
                    ):
                        quest_direct = True
                    else:
                        logger.error("[Step 4/5] HTTP fallback answered the chain but the "
                                     "Formulario could not be reached — aborting this run")
                        self._report(
                            "formulario_submit",
                            json.dumps({"ok": False,
                                        "reason": "quest-http-fallback-no-formulario"}),
                            stage_for("formulario"),
                        )
                        return False
                except Exception as exc:
                    logger.error(f"[Step 4/5] HTTP fallback questionário raised: "
                                 f"{type(exc).__name__}: {str(exc)[:120]}")
                    self._report(
                        "formulario_submit",
                        json.dumps({
                            "ok": False, "reason": "quest-http-fallback-error",
                            "error": type(exc).__name__,
                        }),
                        stage_for("formulario"),
                    )
                    return False

            # By now the page also holds the visa product the answers resolved to. Read it from
            # the DOM. These five values used to come from step_questionnaire()'s HTTP walk of
            # the same chain; now that the browser is the only client that answers it, the
            # browser is also where the answer has to be read — otherwise the form is submitted
            # against defaults that may not match what was actually asked. Failing to read them
            # is not fatal (the defaults still apply), so it must not abort the run.
            try:
                dom_hidden = await page.evaluate(
                    """() => {
                        const out = {};
                        for (const k of ['tipo_visto','tipo_visto_desc','class_visto',
                                         'cod_estada','id_visto_doc']) {
                            const el = document.querySelector('[name="'+k+'"]') ||
                                       document.getElementById(k);
                            if (el && el.value) out[k] = el.value;
                        }
                        return out;
                    }"""
                )
                if dom_hidden:
                    self._quest_hidden.update(dom_hidden)
                    for k, v in dom_hidden.items():
                        form_fields[k] = v
                    logger.info(
                        f"[Step 4/5] Visa product read from Questionario DOM: {dom_hidden}"
                    )
                else:
                    logger.warning(
                        "[Step 4/5] Questionario exposed no visa-type fields — "
                        f"submitting with defaults {self._quest_hidden}"
                    )
            except Exception as exc:
                logger.warning(
                    f"[Step 4/5] Could not read the visa product from the DOM "
                    f"({type(exc).__name__}) — using defaults {self._quest_hidden}"
                )

            # --- QUESTIONÁRIO HOLD MODE (manter sessão no Questionário) -----------
            # FIX (2026-10-28): em vez de fazer hold no Formulário (onde o
            # __RequestVerificationToken expira e a sessão morre), o bot faz
            # hold no Questionário. A cada ~60s, re-preenche os dropdowns
            # (dispatch change events) para manter a sessão ativa via atividade
            # client-side. O HAMMER recupera de erros AJAX automaticamente.
            # Quando o signal de vagas chega, o bot clica #btnContinue →
            # preenche Formulário → submete → Schedule.jsp → /slots → book.
            # Isto é mais rápido que re-login (0 captchas) e mais robusto
            # (o Questionário não tem token CSRF que expira).
            # FIX (2026-11-26): FORM_HOLD_MODE só pode entrar em hold se existir um
            # scout a correr para um dia disparar _signal_slots_found() — sem isso
            # o hold espera até FORM_HOLD_MAX_MINUTES (ou para sempre, se 0) sem
            # NINGUÉM alguma vez sinalizar, bloqueando o fluxo automático até ao
            # calendário/booking. CONCURRENCY_SCOUT=0 agora faz o follower seguir
            # o caminho normal (preenche e submete já) em vez de ficar em hold.
            # FIX (2026-12-02): also on with FOLLOWER_WAIT_LOGGED_IN; skipped when the signal is
            # already "1" (no point holding — go straight on to the Formulário).
            _do_quest_hold = (
                _follower_quest_hold_enabled(self.account) and not await _slots_signaled()
            )
            if _do_quest_hold:
                logger.info(
                    f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                    f"questionário preenchido, entrando em HOLD no Questionário. "
                    f"Re-preenche dropdowns a cada ~60s para manter sessão ativa. "
                    f"Vai clicar #btnContinue quando sentinel sinalizar vagas."
                )
                self._report(
                    "quest_hold_started",
                    f"hold on questionario, re-fill every ~60s",
                    stage_for("formulario"),
                )
                self._swapped = None
                hold_ok = await self._hold_questionario_and_wait_for_signal(page)
                if getattr(self, "_swapped", None):
                    # The proxy died during the hold and the session moved to a new browser
                    # on another proxy (_swap_proxy_keep_session) — continue on that one.
                    context, page = self._swapped
                    self._swapped = None
                if not hold_ok:
                    logger.error(
                        f"[QuestHold] Sessão morreu ou timeout durante hold — "
                        f"abortando (outer retry vai reconstruir)"
                    )
                    self._report(
                        "quest_hold_failed",
                        "session died or timeout during hold",
                        stage_for("formulario"),
                    )
                    return False
                logger.info(
                    f"[QuestHold] Signal recebido! Clicando #btnContinue agora..."
                )
                self._report(
                    "quest_hold_signal_received",
                    "clicking btnContinue after signal",
                    stage_for("formulario"),
                )

            # =========================================================================
            # FIX (2026-10-29 v2): POST-SIGNAL — desligar keepalive, pré-preencher
            # TODOS os campos, SÓ DEPOIS clicar #btnContinue (submit)
            # =========================================================================
            # Fluxo desejado após signal do scout (deixado claro pelo user):
            #   FASE 1: DESLIGAR o keepalive (sair do loop de dispatch events)
            #   FASE 2: RECARREGAR Questionário (estado limpo, sem events pendentes)
            #   FASE 3: PREENCHER TODOS os campos do questionário (HAMMER)
            #   FASE 4: SÓ NO FINAL, clicar #btnContinue (submit)
            #
            # NÃO propagar PlaywrightError para o outer except (que fecharia a
            # sessão no finally e forçaria fresh login → perderia a corrida).
            # =========================================================================
            just_received_signal = _do_quest_hold
            quest_url = f"{BASE_URL}/VistosOnline/Questionario"

            if just_received_signal:
                logger.info(
                    f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                    f"FASE 1/4 — KEEPALIVE DESLIGADO (signal recebido, "
                    f"parou dispatch events)"
                )
                # FIX (2026-10-29): reportar FASE 1 ao dashboard
                try:
                    import dashboard as _dash
                    _dash.update_quest_hold_state(
                        self.account.get("id"),
                        phase=1,
                        phase_detail="KEEPALIVE DESLIGADO",
                        phase_progress=0.25,
                    )
                except Exception:
                    pass

            # A direct Questionario POST has already navigated to the Formulario.
            btn_max_attempts = 0 if quest_direct else (3 if just_received_signal else 1)
            btn_attempt = 0
            btn_clicked = quest_direct
            cont_status = None       # HTTP status of the Continue -> Formulário navigation
            cont_site_parks = 0      # SiteGate parks spent on this step

            while btn_attempt < btn_max_attempts:
                btn_attempt += 1

                # SHORTCUT (2026-12-02): right after the signal the held page is normally still
                # the answered Questionário with #btnContinue showing (the hold reloads+refills
                # it every QUEST_HOLD_RELOAD_MINUTES). Then click Continue straight away instead
                # of reload + re-answer (~20s saved). Anything off -> the full path below.
                shortcut_ok = False
                if just_received_signal and btn_attempt == 1:
                    shortcut_ok, shortcut_why = await self._quest_ready_for_continue(page)
                    logger.info(
                        f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                        + ("SHORTCUT — questionário ainda preenchido, a clicar #btnContinue já "
                           f"(sem reload/re-preenchimento) [{shortcut_why}]"
                           if shortcut_ok else
                           f"shortcut não aplicável ({shortcut_why}) — reload + re-preencher")
                    )

                if just_received_signal and not shortcut_ok:
                    phase_label = "pré-click" if btn_attempt == 1 else f"retry #{btn_attempt - 1}"

                    # FASE 2: RELOAD Questionário (estado limpo)
                    try:
                        logger.info(
                            f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                            f"FASE 2/4 — RELOAD Questionário ({phase_label}) — "
                            f"a recarregar página para estado limpo"
                        )
                        # FIX (2026-10-29): reportar FASE 2 ao dashboard
                        try:
                            import dashboard as _dash
                            _dash.update_quest_hold_state(
                                self.account.get("id"),
                                phase=2,
                                phase_detail=f"RELOAD ({phase_label})",
                                phase_progress=0.50,
                            )
                        except Exception:
                            pass
                        _f2 = await page.goto(
                            quest_url,
                            wait_until="domcontentloaded",
                            timeout=30000,
                        )
                        # SiteGate (2026-12-02): site answering 5xx -> park until it is back,
                        # then redo this attempt (does not use up an attempt).
                        _f2_code = _f2.status if _f2 else None
                        if _f2_code in SITE_DOWN_STATUSES:
                            cont_site_parks += 1
                            if (cont_site_parks <= SITE_DOWN_MAX_PARKS_PER_STEP
                                    and await self._wait_out_5xx("Questionario (pre-click)",
                                                                 _f2_code)):
                                btn_attempt -= 1
                                continue
                        await asyncio.sleep(1.0)
                    except Exception as reload_exc:
                        err_msg = str(reload_exc).splitlines()[0][:100] if str(reload_exc) else ""
                        logger.warning(
                            f"[QuestHold] Reload {phase_label} falhou "
                            f"({type(reload_exc).__name__}: {err_msg}) — tentando continuar"
                        )

                    # FASE 3: PREENCHER TODOS os campos do questionário
                    try:
                        logger.info(
                            f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                            f"FASE 3/4 — A PREENCHER TODOS OS CAMPOS do questionário "
                            f"({phase_label}) — HAMMER recupera erros AJAX"
                        )
                        # FIX (2026-10-29): reportar FASE 3 ao dashboard
                        try:
                            import dashboard as _dash
                            _dash.update_quest_hold_state(
                                self.account.get("id"),
                                phase=3,
                                phase_detail=f"PREENCHER ({phase_label})",
                                phase_progress=0.75,
                                answered_count=0,
                            )
                        except Exception:
                            pass
                        rf_status, rf_info = await self._fill_questionnaire_in_page(page)
                        if rf_status == "done":
                            answered = rf_info.get("answered", []) if rf_info else []
                            logger.info(
                                f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                                f"PREENCHIMENTO COMPLETO ({phase_label}) — "
                                f"campos respondidos: {answered}"
                            )
                            # FIX (2026-10-29): reportar preenchimento completo ao dashboard
                            try:
                                import dashboard as _dash
                                _dash.update_quest_hold_state(
                                    self.account.get("id"),
                                    phase=3,
                                    phase_detail=f"COMPLETO ({phase_label})",
                                    phase_progress=0.85,
                                    answered_count=len(answered) if answered else 7,
                                )
                            except Exception:
                                pass
                        else:
                            logger.warning(
                                f"[QuestHold] Re-fill {phase_label} falhou ({rf_status}) — "
                                f"tentando click mesmo assim"
                            )
                    except Exception as fill_exc:
                        err_msg = str(fill_exc).splitlines()[0][:100] if str(fill_exc) else ""
                        logger.warning(
                            f"[QuestHold] Re-fill {phase_label} erro "
                            f"({type(fill_exc).__name__}: {err_msg}) — tentando click mesmo assim"
                        )

                    # Verificar se #btnContinue está visível antes de clicar
                    try:
                        btn_visible = await page.locator("#btnContinue").first.is_visible(timeout=5000)
                    except Exception:
                        btn_visible = False
                    if not btn_visible:
                        logger.warning(
                            f"[QuestHold] #btnContinue NÃO visível após re-fill ({phase_label}) — "
                            f"tentando click mesmo assim (pode estar oculto mas presente)"
                        )

                # FASE 4: CLICAR #btnContinue (submit) — SÓ DEPOIS de preenchido
                try:
                    logger.info(
                        f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                        f"FASE 4/4 — A CLICAR #btnContinue (submit) — "
                        f"tentativa {btn_attempt}/{btn_max_attempts}"
                    )
                    # FIX (2026-10-29): reportar FASE 4 ao dashboard
                    try:
                        import dashboard as _dash
                        _dash.update_quest_hold_state(
                            self.account.get("id"),
                            phase=4,
                            phase_detail=f"CLICAR (tentativa {btn_attempt}/{btn_max_attempts})",
                            phase_progress=0.95,
                        )
                    except Exception:
                        pass
                    click_timeout = 30000 if btn_attempt == 1 else 15000
                    async with page.expect_navigation(
                        wait_until="domcontentloaded", timeout=45000
                    ) as _cont_nav:
                        await page.locator("#btnContinue").first.click(timeout=click_timeout)
                    try:
                        _cont_resp = await _cont_nav.value
                        cont_status = _cont_resp.status if _cont_resp else None
                    except Exception:
                        cont_status = None
                    btn_clicked = True
                    logger.info(
                        f"[QuestHold] {self.account.get('loginUsername', '?')}: "
                        f"#btnContinue clicado com SUCESSO — navegou para {page.url[:60]}"
                    )
                    # FIX (2026-10-29): limpar estado QuestHold (conta saiu das fases)
                    try:
                        import dashboard as _dash
                        _dash.clear_quest_hold_state(self.account.get("id"))
                    except Exception:
                        pass
                    break
                except PlaywrightError as click_exc:
                    err_first_line = str(click_exc).splitlines()[0][:140] if str(click_exc) else ""
                    logger.warning(
                        f"[QuestHold] Click #btnContinue falhou "
                        f"(tentativa {btn_attempt}/{btn_max_attempts}): "
                        f"{type(click_exc).__name__}: {err_first_line} — "
                        f"NAO vou matar a sessao; tentando reload+refill na MESMA sessao"
                    )
                    try:
                        cur_url = page.url or ""
                    except Exception:
                        cur_url = ""
                    if "Formulario" in cur_url or "ScheduleController" in cur_url:
                        logger.info(
                            f"[QuestHold] Página navegou para {cur_url[:60]} "
                            f"apesar do erro — considerando click bem-sucedido"
                        )
                        btn_clicked = True
                        break
                except Exception as click_exc:
                    err_first_line = str(click_exc).splitlines()[0][:140] if str(click_exc) else ""
                    logger.warning(
                        f"[QuestHold] Click #btnContinue erro não-Playwright "
                        f"(tentativa {btn_attempt}/{btn_max_attempts}): "
                        f"{type(click_exc).__name__}: {err_first_line}"
                    )
                    try:
                        cur_url = page.url or ""
                    except Exception:
                        cur_url = ""
                    if "Formulario" in cur_url or "ScheduleController" in cur_url:
                        btn_clicked = True
                        break

            if not btn_clicked:
                logger.error(
                    f"[QuestHold] Click #btnContinue falhou após {btn_max_attempts} "
                    f"tentativas na MESMA sessao — abortando step_fill_formulario"
                )
                self._report(
                    "formulario_submit",
                    json.dumps({
                        "ok": False,
                        "reason": "btncontinue-click-failed-after-retries",
                        "attempts": btn_max_attempts,
                    }),
                    stage_for("formulario"),
                )
                return False

            if "Formulario" not in page.url:
                logger.error(
                    f"[Step 4/5] Unexpected page after Questionario submit: {page.url}"
                )
                self._report(
                    "formulario_submit",
                    json.dumps(
                        {"ok": False, "reason": "unexpected-page-after-quest-submit"}
                    ),
                    stage_for("formulario"),
                )
                return False

            try:                        
                await page.wait_for_selector("#vistoForm", timeout=15000)
            except Exception:
                page_title = ""
                try:
                    page_title = await page.title()
                except Exception:
                    pass
                logger.error(
                    f"[Step 4/5] #vistoForm not found. Title: {page_title}"
                )

                # =================================================================
                # RECOVERY LOOP (2026-11-05): quando o servidor responde com erro
                # genérico "Request could not be processed", NÃO desistir — voltar
                # ao Questionário, re-preencher, tentar #btnContinue outra vez.
                # Isto recupera sessões que o servidor rejeitou por stress (5xx
                # disfarçado de 200), sem queimar captcha de fresh login.
                # =================================================================
                is_generic_error = (
                    "could not be processed" in page_title.lower()
                    or "não foi possível processar" in page_title.lower()
                    or "unable to complete" in page_title.lower()
                )
                # SiteGate (2026-12-02): Continue -> Formulário answered 5xx = site shedding
                # load. Park until it is back, then run the same recovery (back, re-answer,
                # click again) instead of failing into a fresh login.
                if cont_status in SITE_DOWN_STATUSES:
                    logger.warning(f"[Step 4/5] Continue -> Formulário answered HTTP "
                                   f"{cont_status} — SiteGate")
                    if not await self._wait_out_5xx("Formulario (Continue)", cont_status):
                        self._report(
                            "formulario_submit",
                            json.dumps({"ok": False, "reason": f"site-down-{cont_status}"}),
                            stage_for("formulario"),
                        )
                        return False
                    is_generic_error = True

                if is_generic_error and QUEST_FORM_RECOVERY_RETRIES > 0:
                    logger.warning(
                        f"[Step 4/5] RECOVERY: servidor respondeu com erro genérico — "
                        f"tentando recuperar sessão (até {QUEST_FORM_RECOVERY_RETRIES}x)"
                    )

                    recovery_ok = False
                    for recovery_attempt in range(1, QUEST_FORM_RECOVERY_RETRIES + 1):
                        logger.info(
                            f"[Step 4/5] RECOVERY attempt {recovery_attempt}/"
                            f"{QUEST_FORM_RECOVERY_RETRIES}"
                        )

                        # 1. Voltar ao Questionário (go_back ou navigate direto)
                        try:
                            await page.go_back(
                                wait_until="domcontentloaded", timeout=30000
                            )
                            await asyncio.sleep(1.5)
                            logger.info(
                                f"[Step 4/5] RECOVERY: go_back -> {page.url[:80]}"
                            )
                        except Exception as go_back_exc:
                            logger.warning(
                                f"[Step 4/5] RECOVERY: go_back falhou "
                                f"({type(go_back_exc).__name__}) — navegando "
                                f"diretamente ao Questionário"
                            )
                            try:
                                await page.goto(
                                    quest_url,
                                    wait_until="domcontentloaded",
                                    timeout=30000,
                                )
                                await asyncio.sleep(1.5)
                            except Exception as nav_exc:
                                logger.warning(
                                    f"[Step 4/5] RECOVERY: navegação direta falhou "
                                    f"({type(nav_exc).__name__}) — próxima tentativa"
                                )
                                continue

                        # 2. Verificar se o Questionário carregou (tem dropdowns)
                        has_form = False
                        try:
                            has_form = await page.evaluate(
                                """() => !!(document.querySelector(
                                    'select[id^="cb_question_"]')
                                    || document.querySelector('#questForm')
                                    || document.querySelector('#btnContinue'))"""
                            )
                        except Exception:
                            pass
                        if not has_form:
                            logger.warning(
                                f"[Step 4/5] RECOVERY: Questionário não carregou "
                                f"após go_back — URL={page.url[:80]}"
                            )
                            continue

                        # 3. Re-preencher o questionário (HAMMER recupera de erros AJAX)
                        logger.info(
                            f"[Step 4/5] RECOVERY: a re-preencher questionário..."
                        )
                        rf_status, rf_info = await self._fill_questionnaire_in_page(page)
                        if rf_status != "done":
                            logger.warning(
                                f"[Step 4/5] RECOVERY: re-fill falhou ({rf_status}) "
                                f"— próxima tentativa"
                            )
                            continue

                        answered = rf_info.get("answered", []) if rf_info else []
                        logger.info(
                            f"[Step 4/5] RECOVERY: questionário re-preenchido — "
                            f"campos: {answered}"
                        )

                        # 4. Tentar #btnContinue outra vez
                        try:
                            async with page.expect_navigation(
                                wait_until="domcontentloaded", timeout=45000
                            ) as _rec_nav:
                                await page.locator("#btnContinue").first.click(
                                    timeout=30000
                                )
                            try:
                                _rec_resp = await _rec_nav.value
                                _rec_status = _rec_resp.status if _rec_resp else None
                            except Exception:
                                _rec_status = None
                            if _rec_status in SITE_DOWN_STATUSES:
                                # SiteGate: park, then the next recovery attempt goes again
                                if not await self._wait_out_5xx("Formulario (recovery)",
                                                                _rec_status):
                                    break
                                continue
                            logger.info(
                                f"[Step 4/5] RECOVERY: #btnContinue clicado — "
                                f"a verificar Formulario"
                            )

                            # 5. Verificar se aterrou no Formulario com #vistoForm
                            await page.wait_for_selector(
                                "#vistoForm", timeout=15000
                            )
                            logger.info(
                                f"[Step 4/5] RECOVERY: ✅ SUCESSO — #vistoForm "
                                f"encontrado após {recovery_attempt} tentativa(s)"
                            )
                            recovery_ok = True
                            break

                        except Exception as retry_exc:
                            err_msg = (
                                str(retry_exc).splitlines()[0][:100]
                                if str(retry_exc) else ""
                            )
                            logger.warning(
                                f"[Step 4/5] RECOVERY: tentativa {recovery_attempt} "
                                f"falhou ({type(retry_exc).__name__}: {err_msg}) "
                                f"— próxima tentativa"
                            )
                            continue

                    if not recovery_ok:
                        logger.error(
                            f"[Step 4/5] RECOVERY: esgotado após "
                            f"{QUEST_FORM_RECOVERY_RETRIES} tentativas — a falhar "
                            f"(outer retry vai tentar com proxy diferente)"
                        )
                        self._report(
                            "formulario_submit",
                            json.dumps({
                                "ok": False,
                                "reason": "vistoForm-not-found-recovery-exhausted",
                                "attempts": QUEST_FORM_RECOVERY_RETRIES,
                            }),
                            stage_for("formulario"),
                        )
                        return False
                    # Se recovery_ok=True, continuar o fluxo normal (o código abaixo
                    # já vai encontrar #vistoForm e prosseguir)
                else:
                    # Não é o erro genérico — falhar normalmente (outro problema)
                    self._report(
                        "formulario_submit",
                        json.dumps({"ok": False, "reason": "vistoForm-not-found"}),
                        stage_for("formulario"),
                    )
                    return False

            # Capture the form exactly as the server renders it, BEFORE we touch anything. Every
            # dump we have is post-fill, so we have never been able to tell which values the
            # portal supplies for this applicant and which it expects from us — which is the whole
            # question behind "Erro na Validação da Identidade".
            try:
                pristine = await page.content()
                d = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(d, exist_ok=True)
                pth = os.path.join(
                    d,
                    f"formulario_pristine_{self.account.get('loginUsername', '?')}_{int(time.time())}.html",
                )
                with open(pth, "w", encoding="utf-8") as fh:
                    fh.write(pristine)
                prefill = await page.evaluate(
                    r"""
                    () => {
                        const out = {};
                        document.querySelectorAll('#vistoForm [name]').forEach(el => {
                            if (el.type === 'file' || el.type === 'button' || el.type === 'submit') return;
                            let v = '';
                            if (el.tagName === 'SELECT') {
                                const o = el.options[el.selectedIndex];
                                v = o ? o.value : '';
                            } else if (el.type === 'checkbox' || el.type === 'radio') {
                                if (!el.checked) return;
                                v = el.value;
                            } else { v = el.value; }
                            if (v !== '' && v !== '-1') {
                                out[el.name] = {v: String(v).slice(0, 40),
                                                ro: !!(el.readOnly || el.disabled),
                                                req: (el.className || '').includes('obrigatorio')};
                            }
                        });
                        return out;
                    }
                    """
                )
                logger.info(
                    f"[Step 4/5] Pristine Formulario saved ({len(pristine)}b) -> "
                    f"{os.path.relpath(pth, WORKING_DIR)}"
                )
                logger.info(
                    f"[Step 4/5] Server pre-filled {len(prefill)} fields: "
                    f"{ {k: v['v'] for k, v in prefill.items()} }"
                )
                self._prefill = prefill
            except Exception as exc:
                logger.warning(f"[Step 4/5] Could not capture the pristine form: {exc}")

            # Derive the writable identity fields from what the server already knows about this
            # applicant, instead of shipping the template's constants. The portal fills surname,
            # given names, birth date, sex and passport itself (readonly) and leaves surname-at-
            # birth, place/country of birth, original nationality and the passport issuer/issue
            # date for us — and the template answers those with another person's surname and a
            # literal "+" for place of birth. A real passport carrying that is precisely what
            # "Erro na Validação da Identidade" rejects.
            def _server(field: str) -> str:
                info = (getattr(self, "_prefill", None) or {}).get(field) or {}
                return str(info.get("v") or "")

            derived = {}
            srv_surname = _server("f1")
            if srv_surname:
                # FIX (2026-10-28): remover acentos do apelido de solteiro (f2).
                # O site rejeita acentuação neste campo:
                #   "Apelido solteiro inválido. Atenção não pode usar qualque tipo de acentuação"
                # Isto afetava contas com apelidos como "DJEBATÉ" (acento É).
                import unicodedata
                clean_surname = unicodedata.normalize("NFKD", srv_surname)
                clean_surname = "".join(c for c in clean_surname if not unicodedata.combining(c))
                derived["f2"] = clean_surname.upper()  # apelido de solteiro sem acentos
            srv_nat = _server("f7sf1") or self.nationality
            if srv_nat:
                derived["f6sf1"] = srv_nat  # país de nascimento
                derived["f8"] = srv_nat  # nacionalidade origem
                derived["f15"] = srv_nat  # emitido por
            if derived:
                form_fields.update(derived)
                logger.info(
                    f"[Step 4/5] Identity derived from the server's own values: {derived}"
                )

            set_result = await page.evaluate(
                """
                (fields) => {
                    const results = {set: 0, missing: [], rejected: [], serverFilled: []};
                    for (const [name, value] of Object.entries(fields)) {
                        const el = document.querySelector(`[name="${name}"]`) || document.getElementById(name);
                        if (!el) { results.missing.push(name); continue; }
                        // Server-authoritative fields. The portal pre-fills the applicant's
                        // identity here from the account's own registration — surname, given
                        // name, date of birth, sex, passport, email — and marks them readonly.
                        // Overwriting them with the template's placeholder identity is what
                        // produced "Erro na Validação da Identidade": a real passport number
                        // paired with a name and birth date belonging to nobody. Leave them.
                        if (el.readOnly || el.disabled || el.getAttribute('aria-disabled') === 'true') {
                            results.serverFilled.push(name + '=' + String(el.value).slice(0, 40));
                            continue;
                        }
                        el.value = value;
                        // A <select> silently ignores a value matching no <option> and keeps
                        // whatever was selected before. The consular-post select f0sf1 ships
                        // with an option already selected, so an unnoticed rejection here means
                        // applying to a DIFFERENT consulate while every counter still reads
                        // success. Read the value back; only count it if it actually stuck.
                        if (el.value !== String(value)) {
                            results.rejected.push({
                                name: name,
                                wanted: String(value),
                                got: el.value,
                                options: el.options ? Array.from(el.options).map(function (o) {
                                    return o.value + '=' + (o.text || '').trim().slice(0, 40);
                                }).slice(0, 40) : null,
                            });
                            continue;
                        }
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                        if (el.onchange) { try { el.onchange(); } catch(e) {} }
                        results.set++;
                    }
                    return results;
                }
                """,
                form_fields,
            )
            server_filled = set_result.get("serverFilled") or []
            if server_filled:
                logger.info(
                    f"[Step 4/5] Left {len(server_filled)} server-filled identity fields "
                    f"untouched: {server_filled}"
                )
            rejected = set_result.get("rejected") or []
            logger.info(
                f"[Step 4/5] Filled {set_result['set']}/{len(form_fields)} fields "
                f"({len(set_result['missing'])} missing, {len(rejected)} rejected)"
            )
            try:
                shot_dir = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(shot_dir, exist_ok=True)
                shot_path = os.path.join(
                    shot_dir,
                    f"formulario_filled_{self.account.get('loginUsername', '?')}_{int(time.time())}.png",
                )
                await page.screenshot(path=shot_path, full_page=True)
                logger.info(
                    f"[Step 4/5] Filled-form screenshot -> {os.path.relpath(shot_path, WORKING_DIR)}"
                )
            except Exception as shot_exc:
                logger.warning(
                    f"[Step 4/5] Could not screenshot filled form: {shot_exc}"
                )
            for r in rejected:
                logger.warning(
                    f"[Step 4/5] Field {r['name']} REJECTED the value: "
                    f"wanted={r['wanted']!r} got={r['got']!r}"
                )
                if r.get("options"):
                    logger.warning(f"[Step 4/5]   available options: {r['options']}")
            # The consular post is the one field whose silent rejection changes WHICH consulate
            # the application goes to, so it is the one worth refusing to continue on. Everything
            # else is logged and left to the server to validate.
            posto_rejected = next((r for r in rejected if r["name"] == "f0sf1"), None)
            if posto_rejected:
                logger.error(
                    f"[Step 4/5] Consular post {posto_rejected['wanted']} is NOT offered to this "
                    f"applicant — the form kept {posto_rejected['got']!r}. Aborting rather than "
                    f"silently applying to the wrong consulate."
                )
                self._report(
                    "formulario_submit",
                    json.dumps(
                        {
                            "ok": False,
                            "reason": "posto-not-offered",
                            "wanted": posto_rejected["wanted"],
                            "got": posto_rejected["got"],
                        }
                    ),
                    stage_for("formulario"),
                )
                return False
            self._report(
                "formulario_submit",
                json.dumps({"fields": set_result["set"]}),
                stage_for("formulario"),
            )

            for fname, path in [
                ("foto", SAMPLE_PHOTO_PATH),
                ("file1", SAMPLE_DOCUMENT_PATH),
                ("file2", SAMPLE_DOCUMENT_PATH),
                ("file3", SAMPLE_DOCUMENT_PATH),
                ("file4", SAMPLE_DOCUMENT_PATH),
            ]:
                try:
                    locator = page.locator(f'input[name="{fname}"]')
                    if await locator.count() > 0:
                        await locator.set_input_files(path)
                except Exception as e:
                    logger.warning(f"[Step 4/5] Failed to set file input {fname}: {e}")
            
            await page.wait_for_timeout(1000)
            # =====================================================================
            # FIX (2026-11-04, atualizado 2026-11-05): SITE ATUALIZADO — f25 +
            # RGPDAccepted. O site novo (4 nov 2026) adicionou calcularDuracaoEValidar()
            # no onchange do f31, que calcula f25 = dias entre f30/f31. Sem f25, o
            # servidor rejeita a submissão. 2026-11-05 (portado do v3_fix):
            #   • RGPDAccepted="Y" (o que o popup de privacidade do fluxo manual
            #     define antes do submit) em vez de "true";
            #   • fallback do payload: se o cálculo JS não rodar, f25 recebe
            #     duration_of_stay (nunca segue vazio/default "8");
            #   • verificação pós-preenchimento dos campos críticos com re-injeção
            #     (bloco seguinte) — validarChegadaPartida/cleanPartida podem LIMPAR
            #     campos silenciosamente depois do set_result contar sucesso.
            # =====================================================================
            try:
                await page.evaluate(
                    """
                    (expected) => {
                        // 1. f25 — calcular duração como o site novo faz
                        const f30 = document.getElementById('f30');
                        const f31 = document.getElementById('f31');
                        const f25 = document.getElementById('f25');
                        if (f30 && f31 && f25 && f30.value && f31.value) {
                            const parts30 = f30.value.split('/');
                            const parts31 = f31.value.split('/');
                            if (parts30.length === 3 && parts31.length === 3) {
                                const d1 = new Date(parts30[0], parts30[1]-1, parts30[2]);
                                const d2 = new Date(parts31[0], parts31[1]-1, parts31[2]);
                                const diffDays = Math.ceil(Math.abs(d2 - d1) / (1000*60*60*24));
                                f25.value = String(diffDays);
                            }
                        }
                        // Garantia extra: se o cálculo não rodou (f31 limpo pela
                        // validação, formato inesperado...), usar o valor do payload
                        // (duration_of_stay) — nunca seguir com f25 vazio ou default.
                        if (f25 && (!f25.value) && expected.f25) {
                            f25.value = expected.f25;
                        }
                        // Disparar onchange do f31 para ativar a validação do site
                        if (f31 && f31.value) {
                            f31.dispatchEvent(new Event('change', {bubbles: true}));
                        }
                        // 2. RGPDAccepted = "Y" (valor que o servidor valida)
                        const rgpd = document.getElementById('RGPDAccepted');
                        if (rgpd) rgpd.value = 'Y';
                    }
                    """,
                    {"f25": str(form_fields.get("f25", ""))},
                )
                logger.info('[Step 4/5] FIX site novo: f25 calculado, RGPDAccepted="Y"')
            except Exception as e:
                logger.warning(f"[Step 4/5] Fix site novo falhou (non-fatal): {e}")

            # =====================================================================
            # FIX (2026-11-05, portado do v3_fix): verificação pós-preenchimento
            # dos campos críticos + re-injeção. As funções JS do formulário
            # (validarChegadaPartida, verifMaxDuracaoEstadia, validarDataPosterior,
            # cleanPartida — funcoes.js) podem LIMPAR campos silenciosamente quando
            # as validações falham: o set_result conta 1 set bem-sucedido, mas o
            # onchange disparado logo a seguir pode ter limpo o valor. Ler de volta
            # f0sf1/f30/f31/f25/f14/RGPDAccepted e re-injetar o que foi limpo.
            # Não-destrutivo: qualquer falha aqui não interrompe o fluxo.
            # =====================================================================
            _f25_reinjected: list = []
            _f25_problems: list = []
            try:
                _critical_fields = ["f0sf1", "f30", "f31", "f25", "f14", "RGPDAccepted"]
                _expected = {n: str(form_fields.get(n, "")) for n in _critical_fields}
                _cleared = await page.evaluate(
                    """(names) => {
                        const out = [];
                        for (const n of names) {
                            const el = document.querySelector('[name="' + n + '"]')
                                       || document.getElementById(n);
                            if (!el) { out.push({name: n, status: 'missing'}); continue; }
                            const v = el.value !== undefined ? String(el.value) :
                                       (el.checked ? 'checked' : 'unchecked');
                            out.push({name: n, value: v.slice(0, 50)});
                        }
                        return out;
                    }""",
                    _critical_fields,
                )
                for c in _cleared or []:
                    cname = c.get("name", "")
                    cval = c.get("value", "")
                    cstat = c.get("status", "")
                    if cstat == "missing":
                        # f25 e RGPDAccepted são hidden — podem não estar no DOM se o
                        # template do servidor variar. Apenas logar, não abortar.
                        if cname in ("f25", "RGPDAccepted"):
                            logger.debug(f"[Step 4/5] Critical field {cname} not in DOM (hidden, OK)")
                        else:
                            logger.warning(f"[Step 4/5] Critical field {cname} MISSING from DOM")
                            _f25_problems.append(f"{cname}:missing")
                        continue
                    expected = _expected.get(cname, "")
                    if cname == "f25" and not cval:
                        # f25 pode ter sido limpo por validarChegadaPartida — re-injetar
                        logger.warning(
                            f"[Step 4/5] CRITICAL: f25 foi limpo pela validação JS! "
                            f"Re-injetando duration_of_stay={self.duration_of_stay}"
                        )
                        await page.evaluate(
                            """(v) => {
                                const el = document.querySelector('[name="f25"]')
                                           || document.getElementById('f25');
                                if (el) { el.value = v; }
                            }""",
                            str(self.duration_of_stay),
                        )
                        _f25_reinjected.append("f25")
                    elif cname == "f30" and not cval:
                        logger.error(
                            f"[Step 4/5] CRITICAL: f30 (data de chegada) foi limpo pela "
                            f"validação JS! Provável janela de 6 meses excedida. "
                            f"intended_date={self.intended_date}"
                        )
                        _f25_problems.append("f30:cleared")
                    elif cname == "f31" and not cval:
                        logger.warning(
                            "[Step 4/5] f31 (partida) vazio após onchange — pode ter sido "
                            "limpo pelo cleanPartida(). Re-injetando."
                        )
                        _f31_expected = _expected.get("f31", "")
                        if _f31_expected:
                            await page.evaluate(
                                """(v) => {
                                    const el = document.querySelector('[name="f31"]')
                                               || document.getElementById('f31');
                                    if (el) { el.value = v; }
                                }""",
                                _f31_expected,
                            )
                            _f25_reinjected.append("f31")
                    elif expected and cval != expected and cname not in ("RGPDAccepted",):
                        # campos de identidade preenchidos pelo servidor (readonly) são OK
                        if cname in ("f14", "f0"):
                            logger.info(
                                f"[Step 4/5] {cname} server-filled={cval!r} "
                                f"(expected {expected!r}) — mantendo valor do servidor"
                            )
                        else:
                            logger.warning(
                                f"[Step 4/5] {cname} mismatch: expected={expected!r} got={cval!r}"
                            )
                            _f25_problems.append(f"{cname}:mismatch")
                if _f25_reinjected:
                    self._report(
                        "formulario_critical_fields_cleared",
                        json.dumps({"fields": _f25_reinjected}),
                        stage_for("formulario"),
                    )
                # DIA-D P10: telemetria f25/RGPDAccepted (chip "f25" no dashboard)
                try:
                    if dia_d_kit:
                        if _f25_problems and not _f25_reinjected:
                            dia_d_kit.set_f25_status("error", "; ".join(_f25_problems))
                        elif _f25_reinjected:
                            dia_d_kit.set_f25_status(
                                "re-injected",
                                "re-injetados: " + ",".join(_f25_reinjected),
                                reinjected=len(_f25_reinjected),
                            )
                        else:
                            dia_d_kit.set_f25_status(
                                "ok", "campos críticos confirmados após preenchimento"
                            )
                except Exception:
                    pass
                if _f25_reinjected or _f25_problems:
                    logger.info(
                        f"[Step 4/5] Verificação pós-preenchimento: "
                        f"re-injetados={_f25_reinjected} problemas={_f25_problems}"
                    )
                else:
                    logger.info(
                        "[Step 4/5] Verificação pós-preenchimento: OK — "
                        "f0sf1/f30/f31/f25/f14/RGPDAccepted confirmados"
                    )
            except Exception as _verify_exc:
                # Não-destrutivo: se a verificação falhar, o fluxo continua como antes.
                logger.debug(
                    f"[Step 4/5] post-fill verification skipped: "
                    f"{type(_verify_exc).__name__}: {_verify_exc}"
                )

            # Wait for the getTables fingerprint POST HERE, on the Formulario page, before
            # submitting — this is where the partner's working implementation waits for it
            # ("[Browser-Step5] À espera do fingerprint POST (getTables)" -> "detectado", then
            # "Submetendo Formulario..."). We had only ever looked for it later, on Schedule.jsp,
            # where it frequently never fires at all.
            pre_beacons = [
                u for m, u in getattr(self, "_page_requests", []) if "getTables" in u
            ]
            if not pre_beacons:
                logger.info(
                    "[Step 4/5] Waiting up to 20s for the getTables fingerprint on the "
                    "Formulario page before submitting..."
                )
                for _ in range(40):
                    await asyncio.sleep(0.5)
                    pre_beacons = [
                        u
                        for m, u in getattr(self, "_page_requests", [])
                        if "getTables" in u
                    ]
                    if pre_beacons:
                        break
            if pre_beacons:
                logger.info(
                    f"[Step 4/5] getTables fired on the Formulario page: {pre_beacons}"
                )
                await asyncio.sleep(2)  # let the server record it before we submit
            else:
                logger.warning(
                    "[Step 4/5] getTables never fired on the Formulario page either"
                )

            btn = page.locator("#btnSubmit")
            if await btn.count() == 0:
                logger.error("[Step 4/5] #btnSubmit not found")
                self._report(
                    "formulario_submit",
                    json.dumps({"ok": False, "reason": "btnSubmit-not-found"}),
                    stage_for("formulario"),
                )
                return False

            # --- FORM HOLD MODE desativado: o hold agora é no Questionário ---
            # FIX (2026-10-28): o hold mudou do Formulário para o Questionário.
            # O Formulário tem __RequestVerificationToken que expira → "Perdeu a sessão".
            # O Questionário não tem token CSRF → a sessão mantém-se ativa com
            # re-preenchimento dos dropdowns a cada ~60s.
            # O hold do Questionário já foi feito acima (antes do #btnContinue).
            # Aqui não fazemos hold — o formulário é preenchido e submete imediatamente.

            # FIX (2026-10-29 DIA D): Retry no submit do Formulário — 5 tentativas
            # Se o servidor cair durante o submit (stress mode 30s↑/90s↓), o bot
            # espera e tenta novamente em vez de perder a sessão.
            _form_submit_max_attempts = 5
            _form_submit_success = False
            # SiteGate (2026-12-02): remember the HTTP status of the main-frame document the
            # submit lands on, so a 5xx (site shedding load) is told apart from a rejection.
            _submit_doc = {"status": None}

            def _on_submit_doc(_r):
                try:
                    if _r.request.is_navigation_request() and _r.frame == page.main_frame:
                        _submit_doc["status"] = _r.status
                except Exception:
                    pass

            page.on("response", _on_submit_doc)
            for _form_attempt in range(1, _form_submit_max_attempts + 1):
                try:
                    logger.info(f"[Step 4/5] Submit attempt {_form_attempt}/{_form_submit_max_attempts}")
                    await btn.click(delay=150)
                    # FIX (análise 2026-10-26): os 8s fixos de espera pelos 2 confirm dialogs
                    # viram espera event-driven com teto: o dialog_complete.set() dispara no 2º
                    # dialog ACEITO — quando os 2 chegam rápido (caso normal nos logs de hoje:
                    # 'Dialog #1' e 'Dialog #2' a <1s de distância), a espera era de 8s INTEIRA
                    # morta. Agora: espera o evento com teto de 8s; quando 0 dialogs aparecem
                    # (alguns runs de hoje: 'Only 0/2 confirm dialogs seen'), um 'or early exit'
                    # detecta que o submit já navegou (URL mudou de ScheduleController) e solta
                    # a espera em vez de segurar os 8s todos.
                    try:
                        _dialog_task = asyncio.ensure_future(dialog_complete.wait())
                        _nav_task = asyncio.ensure_future(self._wait_url_left_formulario(page))
                        _done, _pending = await asyncio.wait(
                            [_dialog_task, _nav_task],
                            return_when=asyncio.FIRST_COMPLETED,
                            timeout=8.5,
                        )
                        for _p in _pending:
                            _p.cancel()
                    except asyncio.TimeoutError:
                        logger.warning(f"[Step 4/5] Only {alert_count}/2 confirm dialogs seen")

                    try:
                        await page.wait_for_load_state("networkidle", timeout=30000)
                    except Exception:
                        logger.debug('[silent] networkidle timeout (non-fatal)')
                    await page.wait_for_timeout(300)
                    _form_submit_success = True
                    break
                except Exception as _submit_exc:
                    logger.warning(
                        f"[Step 4/5] Submit attempt {_form_attempt}/{_form_submit_max_attempts} "
                        f"falhou ({type(_submit_exc).__name__}: {str(_submit_exc)[:100]})"
                    )
                    if _form_attempt < _form_submit_max_attempts:
                        _backoff = min(5 * _form_attempt, 15)
                        logger.info(f"[Step 4/5] Servidor pode estar em stress — esperar {_backoff}s e tentar novamente")
                        await asyncio.sleep(_backoff)
                    # NÃO fazer return False aqui — deixar continuar para Fix 2 (recovery)

            try:
                page.remove_listener("response", _on_submit_doc)
            except Exception:
                pass
            if not _form_submit_success:
                logger.warning(
                    f"[Step 4/5] Submit falhou após {_form_submit_max_attempts} tentativas — "
                    f"tentando recovery direto para Schedule.jsp (Fix 2)"
                )

            final_url = page.url
            html = await page.content()
            posto_match = re.search(r"posto_id=(\d+)", final_url)
            self._posto_id = (
                posto_match.group(1) if posto_match else self.consular_post_id
            )

            # SiteGate (2026-12-02): the submit landed on a 5xx -> park until the site is back,
            # then take the direct Schedule.jsp recovery below (session cookies still valid).
            _submit_5xx = _submit_doc["status"] in SITE_DOWN_STATUSES
            if _submit_5xx and not (("calendarDiv" in html) and ("captchaDiv" in html)):
                logger.warning(f"[Step 4/5] Formulário submit answered HTTP "
                               f"{_submit_doc['status']} — SiteGate")
                if not await self._wait_out_5xx("Formulario submit", _submit_doc["status"]):
                    self._report(
                        "formulario_submit",
                        json.dumps({"ok": False,
                                    "reason": f"site-down-{_submit_doc['status']}"}),
                        stage_for("formulario"),
                    )
                    return False

            # Judge by CONTENT, not by URL. When the server rejects the application it re-renders
            # the Formulario and the response URL is still .../ScheduleController?posto_id=N — so a
            # substring test on the URL passes while we are actually looking at the form again,
            # complete with its error box. That misread is why every run reported "Reached
            # Schedule" and then got {"data":{}} from /slots: there was no application to schedule.
            # A genuine Schedule.jsp always carries the captcha widget and the calendar container.
            is_real_schedule = ("calendarDiv" in html) and ("captchaDiv" in html)

            # FIX (2026-10-29 DIA D): Recovery — se não chegámos ao Schedule.jsp
            # (servidor caiu durante o submit), tentar navegar diretamente.
            # A sessão (cookies) ainda é válida. O Formulário pode já ter sido
            # aceite pelo servidor mesmo que a resposta não chegou ao browser.
            if not is_real_schedule and (not _form_submit_success or _submit_5xx):
                logger.warning(
                    "[Step 4/5] RECOVERY: Schedule.jsp não alcançado — tentando "
                    "navegação direta (sessão pode ainda estar ativa)"
                )
                _sched_parks = 0
                _recover_attempt = 0
                while _recover_attempt < 3:
                    _recover_attempt += 1
                    try:
                        _schedule_url = f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={self._posto_id}"
                        _sr = await page.goto(_schedule_url, wait_until="domcontentloaded", timeout=30000)
                        _sr_code = _sr.status if _sr else None
                        if (_sr_code in SITE_DOWN_STATUSES
                                and _sched_parks < SITE_DOWN_MAX_PARKS_PER_STEP):
                            _sched_parks += 1
                            if await self._wait_out_5xx("Schedule.jsp (recovery)", _sr_code):
                                _recover_attempt -= 1  # site was down — not this attempt's fault
                                continue
                        await asyncio.sleep(1)
                        html = await page.content()
                        final_url = page.url
                        is_real_schedule = ("calendarDiv" in html) and ("captchaDiv" in html)
                        if is_real_schedule:
                            logger.info("[Step 4/5] RECOVERY OK — Schedule.jsp alcançado via navegação direta")
                            break
                        logger.warning(f"[Step 4/5] Recovery tentativa {_recover_attempt}/3 — ainda não é Schedule")
                    except Exception as _recover_exc:
                        logger.warning(f"[Step 4/5] Recovery tentativa {_recover_attempt}/3 falhou: {type(_recover_exc).__name__}")
                        await asyncio.sleep(5)
            already_booked = (
                "já tem um pedido registado" in html
                or "ja tem um pedido registado" in html
            )

            def _dump(tag: str) -> str:
                """Persist whatever we landed on. Not having an artifact for the failure paths is
                what let a rejected application read as success for months."""
                try:
                    d = os.path.join(WORKING_DIR, "debug_html")
                    os.makedirs(d, exist_ok=True)
                    path = os.path.join(
                        d,
                        f"{tag}_{self._posto_id}_{self.account.get('loginUsername', '?')}_{int(time.time())}.html",
                    )
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(html)
                    return os.path.relpath(path, WORKING_DIR)
                except Exception as exc:
                    return f"(save failed: {exc})"

            if already_booked:
                logger.error(
                    "[Step 4/5] REJECTED — this applicant already holds a registered "
                    "application with a future appointment. The site's own message: "
                    "'pode alterar a data do agendamento do pedido anterior'. A new "
                    "application cannot be created for this account."
                )
                logger.error(
                    f"[Step 4/5] Page saved -> {_dump('rejected_alreadybooked')}"
                )
                self._report(
                    "formulario_submit",
                    json.dumps({"ok": False, "reason": "already-has-appointment"}),
                    stage_for("formulario"),
                )
                raise AlreadyBookedError(self.account.get("loginUsername", "?"))

            if not is_real_schedule:
                missing = [m for m in ("calendarDiv", "captchaDiv") if m not in html]
                logger.error(
                    f"[Step 4/5] Landed on {final_url} but this is NOT a Schedule page "
                    f"(missing {missing}, {len(html)}b). The application was not accepted. "
                    f"Page saved -> {_dump('notschedule')}"
                )
                # Surface whatever the page says, so the reason is in the log even before anyone
                # opens the artifact.
                for _m in re.finditer(r'class="texto_erro"[^>]*>([^<]{10,300})', html):
                    logger.error(f"[Step 4/5]   site says: {_m.group(1).strip()[:250]}")
                self._report(
                    "formulario_submit",
                    json.dumps(
                        {
                            "ok": False,
                            "reason": "not-schedule-page",
                            "missing": missing,
                            "bytes": len(html),
                        }
                    ),
                    stage_for("formulario"),
                )
                return False

            if "schedule" not in final_url.lower():
                logger.error(
                    f"[Step 4/5] Did not reach Schedule page. final_url={final_url}"
                )
                debug_dir = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(debug_dir, exist_ok=True)
                debug_path = os.path.join(
                    debug_dir, f"formulario_pw_fail_{int(time.time())}.html"
                )
                with open(debug_path, "w", encoding="utf-8") as f:
                    f.write(f"URL: {final_url}\n\n{html}")
                self._report(
                    "formulario_submit",
                    json.dumps(
                        {
                            "ok": False,
                            "reason": "schedule-not-reached",
                            "url": final_url,
                        }
                    ),
                    stage_for("formulario"),
                )
                return False

            self._schedule_html = html

            # Rebuild the httpx jar from Playwright's, preserving each cookie's real domain
            # and path. Do NOT use a bare cookies.set(name, value) loop: httpx defaults that
            # to domain='' path='/', http.cookiejar keys on (domain, path, name), and the
            # server issued Vistos_sid for (pedidodevistos.mne.gov.pt, /VistosOnline) — so a
            # bare set ADDS a second entry instead of updating. Every later request then sends
            # `Vistos_sid=…; Vistos_sid=…`, and dict(self.session.cookies) raises CookieConflict
            # inside _do_fingerprint_check, silently skipping the getTables beacon for the slots
            # step (confirmed 2026-09-03/04 in logs/users/{mariajes13316,ariela51341,diego91129}
            # .log, each immediately before a slots call recorded as "no slots available").
            pw_cookies = await context.cookies()
            self.session.cookies.clear()
            for c in pw_cookies:
                self.session.cookies.set(
                    c["name"],
                    c["value"],
                    domain=(c.get("domain") or "").lstrip("."),
                    path=c.get("path") or "/",
                )
            jar_names = [ck.name for ck in self.session.cookies.jar]
            if len(jar_names) != len(set(jar_names)):
                logger.error(
                    f"[Step 4/5] Duplicate cookies after handoff — getTables will break: {jar_names}"
                )
            logger.debug(f"[Step 4/5] Cookie jar rebuilt from Playwright: {jar_names}")

            # Log the URL itself: self._posto_id falls back to the CONFIGURED id when the URL
            # carries no posto_id, so it can echo what we asked for rather than what we got.
            # The URL is the only server-side evidence of which post we actually landed on.
            logger.info(
                f"[Step 4/5] Reached Schedule page via real browser. Posto ID: {self._posto_id} "
                f"({'from URL' if posto_match else 'FALLBACK — url had no posto_id'}) | url={final_url}"
            )

            # Save the page we actually landed on, every time — not only on failure. The failure
            # branch below already dumps, which means the one case we most need to inspect (a
            # landing that LOOKS fine but whose /slots answers with a wrapper the site's own JS
            # cannot parse) is the only case that leaves no artifact behind.
            try:
                dump_dir = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(dump_dir, exist_ok=True)
                dump_path = os.path.join(
                    dump_dir,
                    f"schedule_{self._posto_id}_{self.account.get('loginUsername', '?')}_{int(time.time())}.html",
                )
                with open(dump_path, "w", encoding="utf-8") as fh:
                    fh.write(html)
                markers = {
                    m: (m in html)
                    for m in (
                        "captchaDiv",
                        "calendarDiv",
                        "vistoForm",
                        "inputPeriodos",
                        "cmbPeriodo",
                        "getSlots",
                        "data-sitekey",
                    )
                }
                logger.info(
                    f"[Step 4/5] Schedule page saved ({len(html)}b) -> "
                    f"{os.path.relpath(dump_path, WORKING_DIR)} | markers={markers}"
                )
            except Exception as exc:
                logger.warning(f"[Step 4/5] Could not save Schedule page: {exc}")
            # Hand the live page to the slots step instead of discarding it. A pure-HTTP /slots
            # is answered by this origin's edge tier, not by the application: it comes back with a
            # DOUBLED 'application/octet-stream, application/json' Content-Type and none of the
            # security headers (CSP/HSTS/Referrer-Policy/X-Content-Type-Options/X-XSS-Protection)
            # that every genuine app response carries, wrapping a {"data":{}} body that the site's
            # own handler could not even parse — it does data.find(...) on an array. This is the
            # same class of block that forced the Formulario leg into a real browser, and /slots
            # was the last valuable request still leaving from outside one.
            self._pw_context = context
            self._pw_page = page
            reqs = getattr(self, "_page_requests", [])
            scripts = [u for m, u in reqs if ".js" in u]
            beacons = [u for m, u in reqs if "getTables" in u]
            logger.info(
                f"[Step 4/5] Page made {len(reqs)} same-origin requests, {len(scripts)} scripts, "
                f"{len(beacons)} getTables beacons"
            )
            logger.info(
                f"[Step 4/5] Scripts the site served us: {sorted(set(scripts))}"
            )

            # A known-working reference implementation (visa_api_bot.py, 2026-09) documents this
            # exact failure mode: solving the slots CAPTCHA immediately on arrival, without waiting
            # for Schedule.jsp's own getTables fingerprint POST to actually fire, means the site has
            # no fresh fingerprint on file for this session when /slots is called — so it answers
            # with the safe {"data":{}} stub regardless of real availability, every time (confirmed
            # empirically: 0/0 real responses across curl_cffi + FAKE_FINGERPRINT=0 + 10 concurrent
            # accounts, all landing here with 0 beacons recorded). page.on('request') above has been
            # listening since before this navigation started, so if the beacon already fired it's
            # already in `reqs` — only actively wait when it hasn't.
            if not beacons:
                # FIX (2026-10-29 DIA D): reduzir espera de 15s para 5s.
                # Com stress mode do servidor, esperar 15s é desperdício.
                # O /slots tem fallback próprio se o fingerprint não fire.
                logger.info(
                    "[Step 4/5] No getTables beacon yet — waiting up to 5s "
                    "(reduced from 15s for DIA D — /slots has fallback)"
                )
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    reqs = getattr(self, "_page_requests", [])
                    beacons = [u for m, u in reqs if "getTables" in u]
                    if beacons:
                        break

            # Landing on Schedule.jsp via the ScheduleController POST/redirect does not reliably
            # run the script that fires the beacon. The partner implementation's fix is simply to
            # navigate to Schedule.jsp again — a plain GET does load and run it. We are already
            # authenticated with a submitted application at this point, so this is no longer the
            # "cold" direct navigation the module docstring warns gets bounced to /VistosOnline/.
            # Gate on the beacon ALONE, not on _tables_ok: Playwright cannot read the getTables
            # response body over CDP ("No resource with given identifier found"), so _tables_ok
            # is never True and gating on it re-navigated on every single run — which destroyed
            # the page's execution context mid-/slots call ("Execution context was destroyed").
            if not beacons:
                schedule_url = (
                    f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={self._posto_id}"
                )
                logger.warning(
                    f"[Step 4/5] getTables handshake not confirmed "
                    f"(beacons={len(beacons)} success={self._tables_ok}) — re-navigating "
                    f"{schedule_url} to force it"
                )
                try:
                    await page.goto(
                        schedule_url, wait_until="domcontentloaded", timeout=30000
                    )
                    for _ in range(20):
                        await asyncio.sleep(0.5)
                        reqs = getattr(self, "_page_requests", [])
                        beacons = [u for m, u in reqs if "getTables" in u]
                        if self._tables_ok:
                            break
                    html = await page.content()
                    self._schedule_html = html
                except Exception as exc:
                    logger.warning(
                        f"[Step 4/5] Re-navigation to Schedule.jsp failed: {exc}"
                    )

            if self._tables_ok:
                logger.info(
                    f"[Step 4/5] getTables WAF handshake CONFIRMED (success=true): {beacons}"
                )
            elif beacons:
                logger.warning(
                    f"[Step 4/5] getTables fired but never answered success=true: {beacons}"
                )
            else:
                logger.warning(
                    "[Step 4/5] getTables beacon still did not fire even after re-navigation "
                    "— proceeding anyway, but /slots is likely to answer with the stub"
                )
            self._report(
                "formulario_submit",
                json.dumps({"ok": True, "via": "playwright"}),
                stage_for("formulario"),
            )
            return True
        finally:
            if getattr(self, "_pw_context", None) is not context:
                await context.close()

    # =========================================================================
    # BROWSER MILITAR (2026-11-05, portado do api_bot_v3) — Modo Leve Máximo
    # para o dia de agendamento. Bloqueia imagens, fontes, media, analytics via
    # route interception + init script de CSS/Worker → -80% tráfego, -70% CPU.
    # Mantém apenas: HTML, jQuery, reCAPTCHA, getTables beacon, AJAX.
    # Telemetria P10: set_light_browser (1x por sessão) +
    # track_light_browser_traffic (contadores ao vivo para o dashboard).
    # =========================================================================
    async def _setup_lightweight_browser(self, context):
        """Configura o browser para modo militar — máximo desempenho.

        No dia de agendamento o site fica pesado (imagens, fontes, GA4, animações).
        Esta função bloqueia tudo isso via route interception + init script.
        Aplicar DEPOIS de context.add_cookies() e ANTES de context.new_page():
        o route é registado ao nível do contexto (cobre todas as páginas criadas
        a partir daqui, incluindo popups/iframes) e o init script idem.
        Retorna o dict de contadores {blocked, allowed} desta sessão.
        """
        allowed = [
            r"pedidodevistos\.mne\.gov\.pt",
            r"recaptcha",
            r"gstatic\.com",
            r"google\.com/recaptcha",
            r"googleapis\.com/recaptcha",
        ]
        blocked = [
            r"\.(png|jpg|jpeg|gif|svg|webp|ico|bmp)(\?|$)",
            r"\.(woff|woff2|ttf|eot|otf)(\?|$)",
            r"\.(mp4|webm|mp3|wav|ogg|flv)(\?|$)",
            r"google-analytics\.com",
            r"googletagmanager\.com",
            r"doubleclick\.net",
            r"facebook\.net",
            r"connect\.facebook\.net",
            r"hotjar\.com",
            r"clarity\.ms",
            r"segment\.com",
            r"mixpanel\.com",
            r"amplitude\.com",
            r"/gtag/js",
            r"/analytics\.js",
            r"/ga\.js",
            r"stats_ga",
            r" collect\?",
            r"youtube\.com",
            r"vimeo\.com",
            r"twitter\.com",
            r"linkedin\.com",
            r"fonts\.googleapis\.com",
            r"fonts\.gstatic\.com/css",
            r"maxcdn\.bootstrapcdn\.com",
            r"cdnjs\.cloudflare\.com/ajax/libs/font-awesome",
            r"use\.fontawesome\.com",
        ]

        request_count = {"blocked": 0, "allowed": 0}

        async def _route_handler(route):
            url = route.request.url
            resource_type = route.request.resource_type
            try:
                for pattern in allowed:
                    if re.search(pattern, url, re.I):
                        request_count["allowed"] += 1
                        self._light_track(0, 1)
                        await route.continue_()
                        return
                for pattern in blocked:
                    if re.search(pattern, url, re.I):
                        request_count["blocked"] += 1
                        self._light_track(1, 0)
                        logger.debug(f"[LightBrowser] BLOCKED: {resource_type} {url[:80]}")
                        await route.abort()
                        return
                is_same_origin = "pedidodevistos.mne.gov.pt" in url
                if not is_same_origin:
                    if resource_type in ("image", "media", "font"):
                        request_count["blocked"] += 1
                        self._light_track(1, 0)
                        await route.abort()
                        return
                request_count["allowed"] += 1
                self._light_track(0, 1)
                await route.continue_()
            except Exception:
                # Route handler nunca pode quebrar a navegação: se o abort/continue
                # falhar (contexto fechado a meio, corrida de teardown), deixa seguir.
                try:
                    await route.continue_()
                except Exception:
                    pass
            # Resumo periódico (a cada 50 bloqueios) sem custo por request
            if request_count["blocked"] and request_count["blocked"] % 50 == 0:
                try:
                    total = request_count["blocked"] + request_count["allowed"]
                    pct = (request_count["blocked"] / total) * 100 if total else 0
                    logger.info(
                        f"[LightBrowser] {request_count['blocked']} blocked / "
                        f"{request_count['allowed']} allowed ({pct:.0f}% blocked)"
                    )
                except Exception:
                    pass

        await context.route("**/*", _route_handler)

        await context.add_init_script(
            """
            (function() {
                const style = document.createElement('style');
                style.textContent = `
                    *, *::before, *::after {
                        animation-duration: 0.001s !important;
                        animation-delay: 0s !important;
                        animation-iteration-count: 1 !important;
                        transition-duration: 0.001s !important;
                        transition-delay: 0s !important;
                    }
                    img, picture, figure {
                        visibility: hidden !important;
                        width: 1px !important;
                        height: 1px !important;
                    }
                    video, audio, iframe[src*="youtube"], iframe[src*="vimeo"] {
                        display: none !important;
                    }
                    iframe[src*="recaptcha"] {
                        visibility: visible !important;
                        width: auto !important;
                        height: auto !important;
                    }
                    body { background: #fff !important; }
                    .header-image, .footer-image, .banner {
                        display: none !important;
                    }
                `;
                (document.head || document.documentElement).appendChild(style);

                // FIX (2026-11-24): NÃO fazer stub de Web Workers. O beacon de
                // bot-detection (DataDome / bs_datefuncs.js) cria um Worker a partir de
                // um blob: URL cujo nome NÃO contém 'getTables' nem 'recaptcha', por isso
                // o stub antigo transformava-o num no-op — o beacon nunca disparava
                // (loader=None, confirmado em run live 2026-11-24) e a sessão nunca
                // validava. O ganho de CPU de bloquear workers é marginal perto de
                // quebrar o login, logo deixamos window.Worker nativo (sem override).

                if (window.performance && window.performance.setResourceTimingBufferSize) {
                    window.performance.setResourceTimingBufferSize(0);
                }

                if (window.Notification) {
                    window.Notification = function() { return { close: () => {} }; };
                    window.Notification.permission = 'denied';
                }

                console.log('[LightBrowser] Modo militar ativo');
            })();
            """
        )

        logger.info("[LightBrowser] Configuração militar aplicada (route interception + CSS injection)")
        # DIA-D P10: 1 sessão de browser militar registada (chip "Militar" no dashboard)
        try:
            if dia_d_kit:
                dia_d_kit.set_light_browser()
        except Exception:
            pass
        return request_count

    def _light_track(self, blocked: int, allowed: int) -> None:
        """Contadores de tráfego do browser militar → telemetria P10 do dia_d_kit.
        Hot path (1x por request): lock de thread é barato perto do round-trip
        do route; nunca lança."""
        try:
            if dia_d_kit:
                dia_d_kit.track_light_browser_traffic(blocked=blocked, allowed=allowed)
        except Exception:
            pass

    # =========================================================================
    # STRIKE LOOP (2026-11-05, portado do api_bot_v3) — Loop agressivo no
    # Schedule.jsp. Quando o servidor está em stress, o reCAPTCHA responde
    # ReCaptchaError (token recusado, sessão viva). Em vez de desistir ou de
    # martelar /slots com a página stale, cada tentativa refresca o Schedule.jsp
    # — o que reminta um widget grecaptcha novo — resolve um captcha novo e
    # tenta /slots outra vez, em loop, até vagas aparecerem ou
    # STRIKE_LOOP_MAX_MINUTES acabar (default 10 min).
    # Contrato de retorno: list não-vazio = vagas encontradas; [] = loop correu
    # até ao fim sem vagas; None = sessão morreu (refresh não resolve).
    # =========================================================================
    async def _strike_loop_schedule(self, source_label: str) -> Optional[list]:
        posto = getattr(self, "_posto_id", self.consular_post_id)
        sched_url = f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={posto}"
        deadline = time.time() + STRIKE_LOOP_MAX_MINUTES * 60
        attempt = 0
        page = getattr(self, "_pw_page", None)
        slots: Optional[list] = None
        logger.warning(
            f"[StrikeLoop] ATIVADO ({source_label}) — refresh do Schedule.jsp + novo "
            f"captcha em loop por até {STRIKE_LOOP_MAX_MINUTES:.0f} min"
        )
        # DIA-D P10: ativar o estado do strike loop (chip "StrikeLoop" no dashboard)
        try:
            if dia_d_kit:
                dia_d_kit.set_strike_loop_active(True)
        except Exception:
            pass
        try:
            while time.time() < deadline:
                attempt += 1
                try:
                    if dia_d_kit:
                        dia_d_kit.inc_strike_loop_attempt()
                except Exception:
                    pass

                # 1. Refresh do Schedule.jsp — novo widget grecaptcha + novo
                #    contexto JS. O token rejeitado morreu com o widget antigo.
                if page is not None and not page.is_closed():
                    try:
                        await page.goto(
                            sched_url, wait_until="domcontentloaded", timeout=20000
                        )
                        try:
                            if dia_d_kit:
                                dia_d_kit.set_site_cycle("up")
                        except Exception:
                            pass
                    except Exception as exc:
                        logger.warning(
                            f"[StrikeLoop] #{attempt} refresh falhou "
                            f"({type(exc).__name__}: {str(exc)[:60]}) — tentando /slots mesmo assim"
                        )
                        try:
                            if dia_d_kit:
                                dia_d_kit.set_site_cycle("down")
                        except Exception:
                            pass
                await asyncio.sleep(random.uniform(1.5, 3.0))

                # 2. /slots com captcha NOVO. O step_get_slots descarta sozinho o
                #    token rejeitado (self._slots_token=None) e resolve um fresco
                #    (capsolver/anticaptcha), tentando também o fetch in-page.
                try:
                    slots = await self.step_get_slots(pre_solved_captcha=None)
                except TRANSPORT_ERRORS as exc:
                    logger.warning(
                        f"[StrikeLoop] #{attempt} /slots transport error "
                        f"({type(exc).__name__}: {str(exc)[:60]}) — backoff e retry"
                    )
                    try:
                        if dia_d_kit:
                            dia_d_kit.set_site_cycle("down")
                            dia_d_kit.record_poll_result(success=False)
                    except Exception:
                        pass
                    await asyncio.sleep(min(30.0, 2.0 * attempt))
                    continue

                if slots:
                    logger.info(
                        f"[StrikeLoop] #{attempt} VAGAS via strike loop! {len(slots)} data(s)"
                    )
                    try:
                        if dia_d_kit:
                            dia_d_kit.set_site_cycle("up")
                            dia_d_kit.record_poll_result(success=True)
                    except Exception:
                        pass
                    break

                if self._session_dead:
                    logger.warning(
                        f"[StrikeLoop] #{attempt} sessão morreu ({self._session_dead}) — "
                        f"abortando strike loop (refresh não resolve)"
                    )
                    slots = None
                    break

                # 3. Captcha rejeitado outra vez ou calendário vazio → refresh e retry
                rejected_again = getattr(self, "_captcha_rejected", False)
                logger.info(
                    f"[StrikeLoop] #{attempt} sem vagas"
                    + (" (captcha rejeitado)" if rejected_again else " (calendário vazio)")
                    + f" — refresh e nova tentativa "
                      f"({max(0.0, (deadline - time.time()) / 60):.1f} min restantes)"
                )
                try:
                    if dia_d_kit:
                        if rejected_again:
                            dia_d_kit.record_poll_result(success=False)
                        else:
                            dia_d_kit.record_poll_result(success=True)
                except Exception:
                    pass
                await asyncio.sleep(random.uniform(2.0, 4.0))
        finally:
            # DIA-D P10: desativar o estado do strike loop, venha o venha como vier
            try:
                if dia_d_kit:
                    dia_d_kit.set_strike_loop_active(False)
            except Exception:
                pass
            self._captcha_rejected = False

        if not slots and not self._session_dead:
            logger.error(
                f"[StrikeLoop] esgotado após {attempt} tentativas "
                f"({STRIKE_LOOP_MAX_MINUTES:.0f} min) — sem vagas"
            )
            self._report(
                "booking_no_availability",
                f"strike-loop exhausted ({attempt} attempts)",
                stage_for("slots_waiting"),
            )
        return slots

    # =========================================================================
    # CAPTCHA PRE-SOLVER — runs in parallel with Step 5, since tokens age ~120s
    # =========================================================================
    async def step_get_slots(
        self, pre_solved_captcha: Optional[str] = None
    ) -> Optional[list]:
        logger.info("[Step 6] Getting appointment slots...")
        # Reset per call: the watcher reads this right after we return to decide whether an
        # empty result means "no slots right now" (keep polling) or "this session is gone"
        # (stop and let the outer retry rebuild it). Those look identical from the outside.
        self._session_dead: Optional[str] = None
        posto_id = getattr(self, "_posto_id", self.consular_post_id)
        schedule_url = f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={posto_id}"
        schedule_action = "SCHEDULE_EVISA"

        self._report("captcha_solving", "schedule", stage_for("slots_solving"))
        if pre_solved_captcha:
            captcha_token = pre_solved_captcha
            self._slots_token, self._slots_token_ts = captcha_token, time.time()
        else:
            # Reuse a recent token instead of buying one per poll. The site's token is good for
            # ~120s; the partner implementation renews at 100s and polls every 10s in between,
            # which is what makes aggressive polling affordable at all — a solve per poll is why
            # this loop used to have to sit at 60s and still cost a captcha every time.
            cached = getattr(self, "_slots_token", None)
            cached_age = time.time() - getattr(self, "_slots_token_ts", 0.0)
            if cached and cached_age < CAPTCHA_TTL:
                captcha_token = cached
                logger.info(
                    f"[Step 6] Reusing schedule captcha token ({cached_age:.0f}s old, "
                    f"TTL {CAPTCHA_TTL}s)"
                )
            else:
                captcha_token = None
                if self.capsolver_key:
                    captcha_token = await solve_captcha(
                        self.capsolver_key,
                        "capsolver",
                        action=schedule_action,
                        website_url=schedule_url,
                        proxy=self.proxy,
                    )
                if not captcha_token:
                    for key in self.anticaptcha_keys:
                        captcha_token = await solve_captcha(
                            key,
                            "anticaptcha",
                            action=schedule_action,
                            website_url=schedule_url,
                            proxy=self.proxy,
                        )
                        if captcha_token:
                            break
                if captcha_token:
                    self._slots_token, self._slots_token_ts = captcha_token, time.time()

        if not captcha_token:
            logger.error("[Step 6] Could not solve schedule CAPTCHA")
            self._report("captcha_failed", "schedule", stage_for("slots_waiting"))
            return None
        self._report(
            "captcha_solved",
            f"schedule len={len(captcha_token)}",
            stage_for("slots_solving"),
        )
        self._prewarm(
            "before slots POST"
        )  # same idle problem as login, and this POST is the prize

        self._do_fingerprint_check(getattr(self, "_schedule_html", ""), schedule_url)

        slots_url = f"{BASE_URL}/VistosOnline/slots"
        slots_data = {"posto_id": posto_id, "captcha": captcha_token}
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={posto_id}",
            # A JSP is free to branch on this, and this endpoint evidently does: the partner's
            # implementation sends it and gets a bare array of 309 dates for posto 3059, while
            # ours omitted it (on the strength of one old capture) and got the {"data":{}}
            # wrapper every single time for the same post, same residence, same endpoint.
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }
        logger.debug(
            f"[Step 6] Slots request URL={slots_url}?posto_id={posto_id} captcha_len={len(captcha_token)}"
        )

        # Primary path: from inside the live page. Kept alongside the httpx call for now so each
        # run produces a direct A/B on the same token, in the same second, over the same session —
        # that comparison is the evidence for whether the edge tier is judging the transport.
        browser = await self._slots_via_browser(captcha_token)
        if browser is not None:
            logger.info(
                f"[Step 6] In-page fetch: HTTP {browser.get('status')} "
                f"ct={browser.get('ct')!r} len={len(browser.get('body') or '')}"
            )

        async def _slots_site_down(code) -> Optional[list]:
            """SiteGate (2026-12-02): /slots answered 5xx = site shedding load, not a dead
            session and not an empty calendar. Park until the probe sees it back, then ask
            again with a fresh captcha (the token was spent on the 5xx)."""
            self._slots_token = None
            self._slots_5xx_parks = getattr(self, "_slots_5xx_parks", 0) + 1
            if (self._slots_5xx_parks <= SITE_DOWN_MAX_PARKS_PER_STEP
                    and await self._wait_out_5xx("/slots", code)):
                return await self.step_get_slots(pre_solved_captcha=None)
            self._report("booking_no_availability", f"http {code} (site down)",
                         stage_for("slots_waiting"))
            return None

        # Don't fall back to the httpx call on a 5xx: that would spend the request on a site
        # that is down and (no JS cookie) draw a 403 that reads as a dead session.
        if browser is not None and browser.get("status") in SITE_DOWN_STATUSES:
            return await _slots_site_down(browser.get("status"))
            logger.debug(f"[Step 6] In-page body: {(browser.get('body') or '')[:300]}")

        # One-shot discriminator. Every /slots answer we have ever recorded — 362 of them, across
        # three postos, three residence countries, ten accounts, both TLS stacks and both token
        # provenances — is the same 12 bytes. A calendar varies; a constant is emitted before any
        # calendar is consulted. And the shape is one the site's own front-end cannot consume:
        # handleServerResponse() does `data = JSON.parse(...)` then `data.find(d => d.date === k)`,
        # so a real answer is a bare ARRAY. So ask what the server is branching on: send it a
        # deliberately bad token, then no token at all. If those answer differently, the captcha is
        # being evaluated and we are past it; if they answer the same 12 bytes, the request never
        # reaches captcha evaluation and the precondition that fails is upstream of it.
        page = getattr(self, "_pw_page", None)
        # Off by default. This answered its question — /slots ignores nothing; it was our token
        # that was being refused — and it is no longer free to run: the bad-token probe draws a
        # 403 HTML page from the bot-detection tier, and the requests that follow it in the same
        # page came back "Failed to fetch". Firing that at a session that has just been handed a
        # real calendar is a bad trade. Set SLOTS_PROBE=1 to bring it back deliberately.
        if (
            os.getenv("SLOTS_PROBE", "0") == "1"
            and not getattr(type(self), "_probe_done", False)
            and page is not None
            and not page.is_closed()
        ):
            type(self)._probe_done = True
            for label, body in (
                ("bad-token", f"posto_id={posto_id}&captcha=NOT_A_REAL_TOKEN"),
                ("no-captcha", f"posto_id={posto_id}"),
                ("bogus-posto", f"posto_id=99999&captcha={quote(captcha_token)}"),
            ):
                try:
                    r = await page.evaluate(
                        """async ([url, body]) => {
                            const r = await fetch(url, {method: 'POST', credentials: 'include',
                                headers: {'Content-Type': 'application/x-www-form-urlencoded',
                                          'X-Requested-With': 'XMLHttpRequest'}, body});
                            return {status: r.status, body: (await r.text()).slice(0, 300)};
                        }""",
                        [f"/VistosOnline/slots?posto_id={posto_id}", body],
                    )
                    logger.info(
                        f"[Probe] {label:<12} HTTP {r['status']} body={r['body']!r}"
                    )
                except Exception as e:
                    logger.warning(f"[Probe] {label} failed: {e}")

            # Two hypotheses survive the parameter probe: (A) the servlet runs but bails on missing
            # session state, or (B) an edge tier answers /slots itself and the servlet never runs.
            # Response headers separate them — Tomcat and a WAF appliance do not describe themselves
            # the same way — and so does a path that does not exist: under (B) a canned body comes
            # back for anything matching the rule, under (A) the container 404s.
            for label, url, method, body in (
                ("slots-GET", f"/VistosOnline/slots?posto_id={posto_id}", "GET", None),
                ("no-such-path", "/VistosOnline/slotsXYZNOPE", "POST", "posto_id=2032"),
                ("Pedidos", "/VistosOnline/Pedidos", "GET", None),
            ):
                try:
                    r = await page.evaluate(
                        """async ([url, method, body]) => {
                            const init = {method, credentials: 'include'};
                            if (body !== null) {
                                init.body = body;
                                init.headers = {'Content-Type': 'application/x-www-form-urlencoded'};
                            }
                            const r = await fetch(url, init);
                            const t = await r.text();
                            const h = {}; r.headers.forEach((v, k) => h[k] = v);
                            return {status: r.status, len: t.length, headers: h,
                                    body: t.slice(0, 200)};
                        }""",
                        [url, method, body],
                    )
                    logger.info(
                        f"[Probe] {label:<12} HTTP {r['status']} len={r['len']} "
                        f"headers={r['headers']}"
                    )
                    if label != "Pedidos":
                        logger.info(f"[Probe] {label:<12} body={r['body']!r}")
                except Exception as e:
                    logger.warning(f"[Probe] {label} failed: {e}")

            # Save the applications list in full — "does this account hold a registered
            # application?" is worth answering from the bytes, not from a stripped snippet.
            try:
                html = await page.evaluate(
                    "async () => (await fetch('/VistosOnline/Pedidos', {credentials:'include'})).text()"
                )
                d = os.path.join(WORKING_DIR, "debug_html")
                os.makedirs(d, exist_ok=True)
                p = os.path.join(d, f"pedidos_{self.account.get('loginUsername', '?')}_{int(time.time())}.html")
                with open(p, "w", encoding="utf-8") as fh:
                    fh.write(html)
                logger.info(f"[Probe] Pedidos saved -> {p}")
            except Exception as e:
                logger.warning(f"[Probe] Pedidos save failed: {e}")

        # A reCAPTCHA token is SINGLE-USE. The in-page call above already redeemed it, so firing
        # this second request with the same token guarantees a spent-token rejection — and its
        # answer is what the rest of this function then judges. Only fall back to it when the
        # in-page path produced nothing at all.
        if browser is not None and browser.get("status") == 200:
            resp = _InPageResponse(browser.get("status"), browser.get("body") or "")
        else:
            resp = self.session.post(
                slots_url,
                data=slots_data,
                params={"posto_id": posto_id},
                headers=headers,
            )
        # The exact Cookie line we sent and the response headers we got back. A 200 carrying a
        # shape the site's own front-end cannot parse is a server-side refusal of some kind, and
        # these two lines are what let us compare our session against a captured browser one.
        logger.debug(
            f"[Step 6] Cookie sent: {resp.request.headers.get('cookie', '(none)')}"
        )
        logger.debug(f"[Step 6] Slots response headers: {dict(resp.headers)}")
        logger.info(
            f"[Step 6] Slots API response (httpx): HTTP {resp.status_code} ({len(resp.text)} chars)"
        )

        # Prefer the in-page answer when we have one: it is the only request path this origin
        # serves from the application tier.
        raw = resp.text
        source = "httpx"
        if browser is not None and browser.get("status") == 200:
            raw = browser.get("body") or ""
            source = "browser"
            if raw.lstrip().startswith("[") and not resp.text.lstrip().startswith("["):
                logger.warning(
                    "[Step 6] TRANSPORT CONFIRMED: the in-page fetch got a slot ARRAY "
                    "while httpx got %r on the same token — /slots must stay in the browser",
                    resp.text[:40],
                )
        logger.info(f"[Step 6] Using {source} response ({len(raw)} chars)")
        logger.debug(f"[Step 6] Full raw response: {raw[:1000]}")

        status = browser.get("status") if source == "browser" else resp.status_code
        if status in SITE_DOWN_STATUSES:
            logger.warning(f"[Step 6] Slots API answered HTTP {status} ({source}) — SiteGate")
            return await _slots_site_down(status)
        if status == 200:
            self._slots_5xx_parks = 0
        if status != 200:
            logger.error(f"[Step 6] Slots API failed ({source}): {status}")
            # 403 is the BD perimeter deny and a 3xx means we were bounced out of the
            # authenticated area. Neither is "the calendar is empty" — both end the session.
            if status == 403 or 300 <= status < 400:
                self._session_dead = f"http-{status}"
            # Whatever else went wrong, do not keep replaying the same token at it.
            self._slots_token = None
            self._report(
                "booking_no_availability", f"http {status}", stage_for("slots_waiting")
            )
            return None

        try:
            result = json.loads(raw)
        except Exception:
            # FIX (2026-10-28): o site responde {"error": ReCaptchaError} (JSON INVÁLIDO —
            # a chave não está quoted) quando o token reCAPTCHA é rejeitado. Antes disto,
            # o bot apanhava-o como "non-json-response" e matava a sessão inteira — perdendo
            # ~90s de setup (login + formulário + Schedule.jsp). Mas a sessão AINDA ESTÁ VIVA,
            # só precisamos de um novo token reCAPTCHA.
            #
            # Sintomas no log (ANTES do fix):
            #   [Step 6] Native getSlots -> HTTP 200 len=26 array=False head='{"error": ReCaptchaError"}'
            #   ERROR - [Step 6] Slots response not JSON
            #   WARNING - [Sentinel] Session unusable (non-json-response) — ending watch
            #
            # Sintomas no log (DEPOIS do fix):
            #   [Step 6] Native getSlots -> HTTP 200 len=26 array=False head='{"error": ReCaptchaError"}'
            #   WARNING - [Step 6] ReCaptchaError — captcha token rejected. Discarding token and re-solving (NOT a dead session).
            #   [Sentinel] poll #N — no slots (continua a pollar, sem matar a sessão)
            if "ReCaptchaError" in raw:
                logger.warning(
                    "[Step 6] ReCaptchaError — captcha token rejected. "
                    "Discarding token and re-solving (NOT a dead session)."
                )
                self._slots_token = None
                self._captcha_rejected = True
                self._report(
                    "booking_no_availability",
                    "captcha-rejected",
                    stage_for("slots_waiting"),
                )
                return []
            logger.error("[Step 6] Slots response not JSON")
            # /slots answers JSON to a live session; HTML here means the site served a page
            # instead — the login screen or an error page — so the session is finished.
            self._session_dead = "non-json-response"
            self._slots_token = None
            logger.debug(f"[Step 6] Non-JSON body head: {raw[:200]!r}")
            return None

        if isinstance(result, dict):
            if result.get("type") == "error":
                desc = str(result.get("description", ""))
                logger.error(f"[Step 6] Slots API error: {desc or 'unknown'}")
                # The site reports a lapsed session as a normal JSON error, so match the
                # wording rather than treating every error as a transient empty result.
                if re.search(r"sess|autentic|login|expir|credenc", desc, re.I):
                    self._session_dead = f"site-error:{desc[:60]}"
                self._report(
                    "booking_no_availability",
                    f"error: {desc}"[:120],
                    stage_for("slots_waiting"),
                )
                return None
            if "data" in result:
                result = result["data"]
                if isinstance(result, dict) and not result:
                    # NOT an empty calendar. {"data":{}} is this server's answer to an invalid or
                    # already-spent captcha, confirmed three ways: (1) the site's own front-end
                    # does data = JSON.parse(responseText) then data.find(d => d.date === k), so a
                    # real answer is a bare ARRAY and this shape would throw; (2) a capture of the
                    # partner's live session shows the same posto returning a real 16-date array
                    # with a good token and exactly these 12 bytes one minute later when he re-fired
                    # it with captcha=null; (3) his own handler calls it "ARMADILHA" (trap) and
                    # reacts by discarding the token and re-solving immediately.
                    # So do not report no-availability and sleep a full poll interval — that turns
                    # one bad token into 25s of blindness. Drop the token and come back fast.
                    logger.warning(
                        '[Step 6] {"data":{}} — captcha rejected (invalid/spent), '
                        "not an empty calendar. Discarding token and re-solving."
                    )
                    self._slots_token = None
                    self._captcha_rejected = True
                    self._report(
                        "booking_no_availability",
                        "captcha-rejected",
                        stage_for("slots_waiting"),
                    )
                    return []
            elif not result:
                self._report(
                    "booking_no_availability", "empty", stage_for("slots_waiting")
                )
                return []
            else:
                logger.warning(
                    f"[Step 6] Unknown dict response format. Keys: {list(result.keys())}"
                )
                return []

        if not isinstance(result, list) or not result:
            logger.warning("[Step 6] No appointment slots available")
            self._report(
                "booking_no_availability",
                f"n={len(result) if isinstance(result, list) else 0}",
                stage_for("slots_waiting"),
            )
            return []

        # Summarise the way the calendar is actually read: the earliest selectable day, how far
        # out it sits, and which months carry anything. A bare count hides the one number that
        # matters — this post offers nothing for roughly the first month, so an empty September
        # means "too soon", not "closed".
        try:
            days = sorted(
                d.get("date") for d in result if isinstance(d, dict) and d.get("date")
            )
            first = datetime.strptime(days[0], "%Y-%m-%d").date() if days else None
            lead = (first - datetime.now().date()).days if first else None
            months = sorted({d[:7] for d in days})
            logger.info(
                f"[Step 6] SLOTS OPEN — {len(result)} selectable dates, earliest {days[0]} "
                f"(+{lead}d), months {months[:6]}{'...' if len(months) > 6 else ''}"
            )
        except Exception:
            logger.info(f"[Step 6] {len(result)} dates with slots available")
        self._report("slots_available", f"n={len(result)}", stage_for("slots_solving"))
        return result

    async def _slots_via_browser(self, captcha_token: str) -> Optional[dict]:
        """Ask for slots the way the page itself does.

        The page mints its own token with grecaptcha.enterprise.execute() and hands it to
        getSlots(). Everywhere else we had substituted our own artifact for the page's, the site
        rejected it — the Formulario needed a real browser submit, and a solver token is the last
        remaining substitution on this path. So try the page's native token first and fall back to
        the solver's, logging which one answered: the pair is the evidence for whether the token's
        provenance is what /slots is judging.
        """
        page = getattr(self, "_pw_page", None)
        if page is None or page.is_closed():
            return None
        posto_id = getattr(self, "_posto_id", self.consular_post_id)

        native = None
        try:
            probe = await page.evaluate(
                """
                async ([sitekey, action]) => {
                    const out = {
                        hasGrecaptcha: typeof window.grecaptcha !== 'undefined',
                        hasEnterprise: !!(window.grecaptcha && window.grecaptcha.enterprise),
                        scripts: Array.from(document.querySelectorAll('script[src]'))
                            .map(s => s.src).filter(s => /recaptcha|gstatic|google/i.test(s)).slice(0, 5),
                        widgets: document.querySelectorAll('[data-sitekey]').length,
                        token: null, error: null,
                    };
                    const g = (window.grecaptcha && window.grecaptcha.enterprise) || window.grecaptcha;
                    if (!g || !g.execute) { out.error = 'grecaptcha.execute unavailable'; return out; }
                    try {
                        await new Promise(res => (g.ready ? g.ready(res) : res()));
                        out.token = await g.execute(sitekey, {action});
                    } catch (e) { out.error = String((e && e.message) || e).slice(0, 200); }
                    return out;
                }
                """,
                [SITE_KEY, "SCHEDULE_EVISA"],
            )
            # Say what the page actually has. The previous version returned a bare null when
            # grecaptcha was missing and logged nothing, so the one experiment that mattered —
            # does a page-minted token behave differently from a solver's — silently never ran.
            logger.info(
                f"[Step 6] grecaptcha on page: present={probe.get('hasGrecaptcha')} "
                f"enterprise={probe.get('hasEnterprise')} widgets={probe.get('widgets')} "
                f"scripts={probe.get('scripts')}"
            )
            if probe.get("error"):
                logger.warning(
                    f"[Step 6] Page could not mint a token: {probe['error']}"
                )
            native = probe.get("token")
        except Exception as exc:
            logger.warning(
                f"[Step 6] grecaptcha probe failed: {type(exc).__name__}: {str(exc)[:140]}"
            )

        # Call the page's OWN getSlots(), not a fetch of our own.
        #
        # Schedule.jsp creates one XMLHttpRequest at load time (`var xmlhttp = new getXMLObject()`)
        # and getSlots(posto, token) issues the request through it; handleServerResponse() then
        # parks the parsed result in the page-global `data` and reveals the calendar. A request we
        # build ourselves — fetch or a fresh XHR — does not carry that context, and this origin
        # answers it differently: a working reference implementation records getting Schedule.jsp's
        # own HTML back instead of JSON, and we have been getting a {"data":{}} wrapper that the
        # array-shaped `data` the page expects never looks like. So hand the token to the page and
        # read what its own plumbing produces.
        # Solver token only. `native` comes from grecaptcha.enterprise.execute(SITE_KEY, {action}),
        # which is the score-flow API — but this page renders a VISIBLE v2 checkbox widget
        # (data-callback="onCaptchaSuccess", anchor iframe size=normal, 304x78), and execute() on
        # one of those is refused: 373 "Invalid site key or not loaded in api.js" in our own log.
        # So `native` has never once been a token, and preferring it only ever cost a branch.
        token = captcha_token
        attempts = [("solver-token", captcha_token)]

        # Read the transport, not the page global. Schedule.jsp parks the parsed result in a
        # page variable whose NAME VARIES BY POSTO — `data` on 2032, `tdata` on 3109 (both seen
        # in captures of handleServerResponse) — so polling for `data` alone silently misses a
        # real answer on any post that uses the other name. `xmlhttp.responseText` is the same
        # object the site's own handler reads and is named identically everywhere.
        result = await page.evaluate(
            """
            ([posto, token]) => new Promise((resolve) => {
                if (typeof getSlots !== 'function') {
                    resolve({err: 'no getSlots on page'}); return;
                }
                if (typeof xmlhttp === 'undefined' || !xmlhttp) {
                    resolve({err: 'no xmlhttp on page'}); return;
                }
                try { getSlots(posto, token); }
                catch (e) { resolve({err: 'getSlots threw: ' + (e && e.message || e)}); return; }
                let n = 0;
                const iv = setInterval(() => {
                    n++;
                    if (xmlhttp.readyState === 4) {
                        clearInterval(iv);
                        const text = xmlhttp.responseText || '';
                        let parsed = null;
                        try { parsed = JSON.parse(text); } catch (e) {}
                        resolve({err: null, status: xmlhttp.status, text: text,
                                 isArray: Array.isArray(parsed),
                                 count: Array.isArray(parsed) ? parsed.length : 0});
                    } else if (n >= 40) {           // 40 x 500ms = 20s
                        clearInterval(iv);
                        resolve({err: 'xmlhttp never reached readyState 4',
                                 sawState: xmlhttp.readyState});
                    }
                }, 500);
            })
            """,
            [str(posto_id), token],
        )

        if result.get("err"):
            logger.warning(
                f"[Step 6] Native getSlots did not deliver: {result['err']}"
                + (
                    f" (readyState = {result.get('sawState')})"
                    if result.get("sawState")
                    else ""
                )
            )
        else:
            body = result.get("text") or ""
            logger.info(
                f"[Step 6] Native getSlots -> HTTP {result.get('status')} "
                f"len={len(body)} array={result.get('isArray')} head={body[:60]!r}"
            )
            # The page's own XHR has now SPENT this token — reCAPTCHA tokens are single-use, and
            # Schedule.jsp's handleServerResponse ends with an unconditional
            # grecaptcha.enterprise.reset(). Re-firing the same token below could only ever be
            # refused, and its refusal ({"data":{}}) would then be logged as if it were the
            # server's verdict on availability. So this answer is the answer, whatever it says.
            return {"status": result.get("status") or 200, "ct": "native", "body": body}

        # Only reached when the native call never ran at all, so the token is still unspent.
        last = None
        for label, tok in attempts:
            try:
                res = await page.evaluate(
                    """
                    async ([posto, token]) => {
                        const r = await fetch('/VistosOnline/slots?posto_id=' + encodeURIComponent(posto), {
                            method: 'POST',
                            headers: {'Content-Type': 'application/x-www-form-urlencoded',
                                      'X-Requested-With': 'XMLHttpRequest'},
                            body: 'posto_id=' + encodeURIComponent(posto) + '&captcha=' + encodeURIComponent(token),
                            credentials: 'same-origin',
                        });
                        return {status: r.status, ct: r.headers.get('content-type'), body: await r.text()};
                    }
                    """,
                    [str(posto_id), tok],
                )
            except Exception as exc:
                logger.warning(
                    f"[Step 6] Fallback fetch ({label}) failed: {type(exc).__name__}: {exc}"
                )
                continue
            body = (res or {}).get("body") or ""
            logger.info(
                f"[Step 6] fallback {label}: HTTP {res.get('status')} len={len(body)} head={body[:60]!r}"
            )
            last = res
            if body.lstrip().startswith("["):
                return res
        return last

    # =========================================================================
    # STEP 6b: Hold the arrived session and watch for a release
    # =========================================================================
    async def _watch_for_slots(
        self, first_token: Optional[str] = None
    ) -> Optional[list]:
        """Dispatcher (v4 fusion — portado do Code B): claim the SENTINEL role, or become
        a FOLLOWER.

        Sentinel mode (default ON): the first account to reach this method claims the
        sentinel role and polls /slots aggressively (every ~15s). All other accounts
        become followers — they stay in keepalive-only mode (zero captchas) and wait
        on a shared asyncio.Event. When the sentinel finds slots, it sets the event
        and all followers fire /slots simultaneously (1 captcha each, staggered).

        If SENTINEL_MODE is disabled, every account runs as an independent adaptive
        watcher (the original Code A behavior, no coordination).

        FIX (2026-10-28): Scout pattern — se a conta tem is_scout=True (marcada no
        creds_2.csv), é FORÇADA a ser SENTINEL (poll /slots, signal aos followers,
        NÃO agendar). Se is_scout=False (default, conta real), é FORÇADA a ser
        FOLLOWER (keepalive-only até signal, depois fire /slots + agendar).

        Isto permite usar contas "feitiço" descartáveis para sondar /slots sem
        arriscar o IP das contas reais. Se o scout for bloqueado, os reais continuam
        intactos (proxy diferente) e o re-election elegerá um novo scout.
        """
        if not SENTINEL_MODE:
            return await self._sentinel_watch(first_token, generation=0, is_legacy=True)

        _init_sentinel()
        account_id = self.account.get("id")
        username = self.account.get("loginUsername", "?")
        is_scout = bool(self.account.get("is_scout", False))

        # FIX (2026-10-28): Scout pattern — scouts são sempre sentinel, reais sempre
        # follower. Se is_scout, tenta ser sentinel imediatamente (sem competição
        # com os workers reais, que só tentam ser follower).
        if is_scout:
            claimed, gen = await _try_claim_sentinel(account_id)
            if claimed:
                logger.info(f"[Scout] {username} (SCOUT) claimed the SENTINEL role "
                            f"(gen {gen}) — polling /slots aggressively every "
                            f"~{WATCH_INTERVAL_FAST_SENTINEL:.0f}s, will signal all "
                            f"followers on hit (will NOT book — scout only)")
                self._report(
                    "scout_sentinel_claimed",
                    f"gen {gen}, polling every {WATCH_INTERVAL_FAST_SENTINEL:.0f}s, scout-only",
                    stage_for("slots_solving"),
                )
                return await self._sentinel_watch(first_token, generation=gen)
            else:
                # Já há um scout ativo — este scout torna-se follower mas continua
                # a não agendar (is_scout=True). Provavelmente um scout extra.
                logger.info(f"[Scout] {username} (SCOUT) is FOLLOWER (sentinel gen {gen}) "
                            f"— keepalive-only, will fire /slots on signal (will NOT book)")
                self._report(
                    "scout_follower_waiting",
                    f"keepalive-only, sentinel gen {gen}, scout-only (no booking)",
                    stage_for("slots_waiting"),
                )
                return await self._follower_watch(first_token, generation=gen)

        # Conta REAL (is_scout=False): sempre follower, nunca sentinel.
        # Só se torna sentinel se TODOS os scouts estiverem indisponíveis (re-election).
        # Isto protege os IPs das contas reais: o WAF bloqueia os scouts, não os reais.
        claimed, gen = await _try_claim_sentinel(account_id)
        if claimed:
            logger.info(f"[Real] {username} (REAL) claimed SENTINEL role (gen {gen}) "
                        f"— no scout was active, real account stepping up as sentinel. "
                        f"Polling /slots aggressively every ~{WATCH_INTERVAL_FAST_SENTINEL:.0f}s")
            self._report(
                "sentinel_claimed",
                f"gen {gen}, polling every {WATCH_INTERVAL_FAST_SENTINEL:.0f}s (no scout active)",
                stage_for("slots_solving"),
            )
            return await self._sentinel_watch(first_token, generation=gen)
        else:
            logger.info(f"[Real] {username} (REAL) is FOLLOWER (sentinel gen {gen}) — "
                        f"keepalive-only (zero captchas) until sentinel signals slots found")
            self._report(
                "follower_waiting",
                f"keepalive-only, sentinel gen {gen}, will fire /slots on signal",
                stage_for("slots_waiting"),
            )
            return await self._follower_watch(first_token, generation=gen)

    async def _sentinel_watch(self, first_token, generation: int,
                              is_legacy: bool = False) -> Optional[list]:
        """The SENTINEL polls /slots aggressively and signals followers on hit.

        If is_legacy=True (SENTINEL_MODE disabled), every account runs this as an
        independent adaptive watcher with no signaling — the original Code A behavior.

        Adaptive cadence: FAST (15s for sentinel, 30s for legacy) when the server
        answers, SLOW (90s) after WATCH_ERRORS_FOR_SLOW consecutive transport errors.
        Resets to FAST on any successful poll.

        On slots found: calls _signal_slots_found() to wake all followers, then returns.
        On session death / deadline: calls _signal_sentinel_dead() so followers re-elect.
        In finally: releases the sentinel claim so a follower can take over.
        """
        account_id = self.account.get("id")
        posto = getattr(self, "_posto_id", self.consular_post_id)
        started = time.time()
        deadline = (
            started + SLOT_WATCH_MAX_MINUTES * 60
            if SLOT_WATCH_MAX_MINUTES > 0
            else None
        )
        poll = 0
        last_heartbeat = started
        consecutive_errors = 0
        fast_interval = WATCH_INTERVAL_FAST if is_legacy else WATCH_INTERVAL_FAST_SENTINEL
        current_interval = fast_interval
        # DIA D: stealth mode (jitter lognormal) + sniper mode (2s na ultima milha)
        _dia_d = dia_d_kit if dia_d_kit else None
        # FIX (2026-10-28): keepalive URL configurável via KEEPALIVE_PAGE.
        # Sentinels podem usar Schedule.jsp (default) ou outra página mais discreta.
        schedule_url = self._keepalive_url()
        last_keepalive = time.time()
        role_label = "Watch" if is_legacy else "Sentinel"

        logger.info(
            f"[{role_label}] Armed on posto {posto} — adaptive /slots polling "
            f"(fast={fast_interval:.0f}s, slow={WATCH_INTERVAL_SLOW:.0f}s after "
            f"{WATCH_ERRORS_FOR_SLOW} errors), keepalive every {WATCH_KEEPLIVE_INTERVAL:.0f}s"
            + ("" if deadline is None else f" for up to {SLOT_WATCH_MAX_MINUTES:.0f} min")
            + f"; samples -> {os.path.relpath(SLOT_POLL_CSV, WORKING_DIR)}"
        )

        try:
            while True:
                poll += 1
                t0 = time.time()
                try:
                    slots = await self.step_get_slots(
                        pre_solved_captcha=first_token if poll == 1 else None
                    )
                except TRANSPORT_ERRORS as exc:
                    consecutive_errors += 1
                    # DIA D: registar falha para stress detector + telemetria P10
                    # (site down — o servidor não respondeu a este poll)
                    if _dia_d:
                        _dia_d.record_poll_result(success=False)
                        _dia_d.set_site_cycle("down")
                    if consecutive_errors >= WATCH_ERRORS_FOR_SLOW and current_interval != WATCH_INTERVAL_SLOW:
                        current_interval = WATCH_INTERVAL_SLOW
                        logger.info(f"[{role_label}] {consecutive_errors} consecutive transport "
                                    f"errors — switching to SLOW cadence ({WATCH_INTERVAL_SLOW:.0f}s) "
                                    f"to conserve captchas while the server flaps")
                    logger.warning(
                        f"[{role_label}] poll #{poll} transport error "
                        f"({type(exc).__name__}: {str(exc)[:80]}) — "
                        f"{consecutive_errors}/{WATCH_MAX_CONSECUTIVE_ERRORS} in a row, session kept"
                    )
                    self._record_poll(
                        poll, f"XPORT:{type(exc).__name__}", 0,
                        int((time.time() - t0) * 1000),
                    )
                    if consecutive_errors >= WATCH_MAX_CONSECUTIVE_ERRORS:
                        logger.error(f"[{role_label}] {consecutive_errors} consecutive transport "
                                     f"errors — path through this proxy is unusable, abandoning session")
                        return None
                    # FIX (2026-12-03): the PROXY refusing the tunnel (not the site flapping)
                    # won't heal by waiting — the session is tied to that dead exit. Give up
                    # after 3 in a row (instead of 50 ≈ 12 min + a captcha per poll), rest
                    # the proxy, and let the worker log in again on another one.
                    if consecutive_errors >= 3 and "CONNECT tunnel failed" in str(exc):
                        note_proxy_blocked(self.proxy, exc)
                        # Move the logged-in session to another proxy first (no re-login).
                        new_page = await self._swap_proxy_keep_session(
                            f"{role_label} watch", f"{BASE_URL}/VistosOnline/Schedule.jsp"
                            f"?posto_id={posto}", must_contain="getSlots")
                        if new_page is not None:
                            consecutive_errors = 0
                            current_interval = fast_interval
                            continue
                        logger.error(f"[{role_label}] Proxy refuses the tunnel "
                                     f"{consecutive_errors}x in a row — abandoning this session, "
                                     f"re-login on another proxy")
                        return None
                    # DIA D: usar stealth/sniper interval no sleep
                    if _dia_d and _dia_d.should_sniper_mode(SLOT_OPEN_HOUR, SLOT_OPEN_MINUTE, SLOT_OPEN_TZ):
                        sleep_s = _dia_d.get_sniper_interval()
                        logger.info(f"[{role_label}] SNIPER MODE — sleep {sleep_s:.1f}s")
                    elif _dia_d:
                        sleep_s = _dia_d.stealth_poll_interval(current_interval)
                    else:
                        sleep_s = current_interval * 0.5
                    await asyncio.sleep(sleep_s)
                    continue
                consecutive_errors = 0
                self._strike_consecutive = 0
                if current_interval != fast_interval:
                    logger.info(f"[{role_label}] Server back up — switching to FAST cadence "
                                f"({fast_interval:.0f}s) to catch the release")
                    current_interval = fast_interval
                # DIA D: registar resultado para stress detector + telemetria P10
                # (site up — o servidor respondeu, mesmo que com calendário vazio)
                if _dia_d:
                    _dia_d.record_poll_result(success=True)
                    _dia_d.set_site_cycle("up")
                elapsed_ms = int((time.time() - t0) * 1000)
                watched_min = (time.time() - started) / 60

                if slots:
                    logger.info(f"[{role_label}] SLOTS FOUND on poll #{poll} after "
                                f"{watched_min:.1f} min — {len(slots)} date(s) available")
                    self._record_poll(poll, "FOUND", len(slots), elapsed_ms)
                    # DIA D: Telegram alert
                    if _dia_d:
                        _dia_d.alert_slots_found(self.account.get("loginUsername", "?"), len(slots))
                    # Signal all followers to wake up and fire /slots in a burst
                    if not is_legacy:
                        logger.info(f"[Sentinel] SIGNALING ALL FOLLOWERS to fire /slots NOW — "
                                    f"waking all waiting follower accounts")
                        _signal_slots_found(slots)
                    return slots

                if self._session_dead:
                    logger.warning(f"[{role_label}] Session unusable on poll #{poll} after "
                                   f"{watched_min:.1f} min ({self._session_dead}) — ending watch")
                    self._record_poll(poll, f"DEAD:{self._session_dead}", 0, elapsed_ms)
                    return None

                self._record_poll(
                    poll, "EMPTY" if slots is not None else "ERROR", 0, elapsed_ms
                )
                logger.info(f"[{role_label}] poll #{poll} @ {datetime.now().astimezone():%H:%M:%S %Z} — "
                            f"no slots ({watched_min:.1f} min watched, cadence={current_interval:.0f}s)")

                if deadline and time.time() >= deadline:
                    logger.info(f"[{role_label}] Window elapsed after {poll} polls — nothing opened")
                    if not is_legacy:
                        _signal_sentinel_dead()
                    return []

                # Hold the dashboard claim. /api/account/claim frees any account whose lastEventAt
                # is older than 15 minutes, so a silent watcher would eventually have its own
                # account claimed out from under it. Report well inside that window, but not once
                # per poll — at this cadence that would be ~1400 Event rows a day per account.
                if time.time() - last_heartbeat > 480:
                    self._report(
                        "booking_no_availability",
                        f"{role_label.lower()}: {poll} polls / {watched_min:.0f} min, calendar empty",
                        stage_for("slots_waiting"),
                    )
                    last_heartbeat = time.time()

                # A rejected captcha is not an empty calendar, so it must not cost an empty
                # calendar's wait. Come straight back with a fresh token instead of staying blind
                # for a full interval — during which the post may open and close again.
                if getattr(self, "_captcha_rejected", False):
                    self._captcha_rejected = False
                    self._strike_consecutive = getattr(self, "_strike_consecutive", 0) + 1
                    # STRIKE LOOP (portado do v3, 2026-11-05): rejeições repetidas = stress.
                    # Depois de STRIKE_LOOP_AFTER_REJECTIONS recusas seguidas, ativar o loop
                    # agressivo: refresh do Schedule.jsp (novo widget grecaptcha) + novo captcha
                    # em loop, até vagas ou STRIKE_LOOP_MAX_MINUTES (default 10 min).
                    if STRIKE_LOOP and self._strike_consecutive >= STRIKE_LOOP_AFTER_REJECTIONS:
                        logger.warning(
                            f"[{role_label}] {self._strike_consecutive} captchas rejeitados "
                            f"seguidos — STRIKE LOOP no Schedule.jsp"
                        )
                        _strike_slots = await self._strike_loop_schedule(role_label)
                        self._strike_consecutive = 0
                        if _strike_slots:
                            return _strike_slots
                        # Loop esgotou (ou sessão morreu): volta ao ciclo normal —
                        # o keepalive do próximo poll deteta sessão morta se for o caso.
                        await asyncio.sleep(random.uniform(2.0, 5.0))
                        continue
                    await self._human_delay(1.5, 3.0)
                    continue

                wait = current_interval * random.uniform(0.85, 1.25)

                # Keepalive between polls — keep the session cookie alive through the
                # long uncertainty window without spending a captcha.
                if wait > WATCH_KEEPLIVE_INTERVAL and (time.time() - last_keepalive) > WATCH_KEEPLIVE_INTERVAL:
                    alive = await self._keepalive_get(schedule_url, watched_min)
                    if not alive:
                        self._record_poll(poll, "DEAD:keepalive-redirect", 0, elapsed_ms)
                        return None
                    last_keepalive = time.time()

                await asyncio.sleep(wait)
        finally:
            # Release the sentinel claim so a follower can claim it during re-election.
            if not is_legacy:
                _release_sentinel_claim(account_id)

    async def _follower_watch(self, first_token, generation: int) -> Optional[list]:
        """A FOLLOWER stays in keepalive-only mode (zero captchas) and waits for the
        sentinel's signal. When the signal fires:
          - If _sentinel['found'] is True: fire /slots immediately (staggered), return result.
          - If _sentinel['found'] is False: the sentinel died — try to re-elect.
        The follower also sends periodic keepalive GETs to keep its own session alive
        during the long wait, and reports heartbeats to the dashboard."""
        account_id = self.account.get("id")
        posto = getattr(self, "_posto_id", self.consular_post_id)
        started = time.time()
        deadline = (
            started + SLOT_WATCH_MAX_MINUTES * 60
            if SLOT_WATCH_MAX_MINUTES > 0
            else None
        )
        # FIX (2026-10-28): keepalive URL configurável via KEEPALIVE_PAGE.
        # Followers DEVEM usar uma página NÃO-Schedule.jsp (questionario/pedidos/home)
        # para evitar parecer polling de /slots ao WAF. O Schedule.jsp só é carregado
        # quando o signal chega (refresh explícito antes de fire /slots).
        schedule_url = self._keepalive_url()
        last_keepalive = time.time()
        last_heartbeat = started
        my_gen = generation

        logger.info(f"[Follower] Waiting for sentinel signal (gen {my_gen}), "
                    f"keepalive every {WATCH_KEEPLIVE_INTERVAL:.0f}s")

        while True:
            if deadline and time.time() >= deadline:
                logger.info(f"[Follower] Window elapsed — sentinel never signaled slots, giving up")
                return []

            # Wait for the sentinel's signal, but wake up periodically for keepalive + deadline.
            # FIX (2026-12-03): with CONCURRENCY_SCOUT=0 followers only ever listened to the
            # IN-PROCESS sentinel — the signal server (control-room START, a scout on another
            # device) never woke them. Now they also check it every SIGNAL_POLL_INTERVAL_SECONDS
            # and a "1" there counts exactly like the sentinel finding slots.
            try:
                await asyncio.wait_for(
                    _sentinel["event"].wait(),
                    timeout=min(WATCH_KEEPLIVE_INTERVAL, SIGNAL_POLL_INTERVAL_SECONDS),
                )
            except asyncio.TimeoutError:
                if not _sentinel.get("found") and await _check_signal_backend():
                    logger.info(f"[Follower] Signal server says 1 — firing /slots now "
                                f"(not waiting for the in-process sentinel)")
                    _sentinel["found"] = True
                    _sentinel["event"].set()
                    continue
                if time.time() - last_keepalive < WATCH_KEEPLIVE_INTERVAL:
                    continue
                # No signal yet. Send keepalive, report heartbeat, keep waiting.
                watched_min = (time.time() - started) / 60
                alive = await self._keepalive_get(schedule_url, watched_min)
                if not alive:
                    logger.warning(f"[Follower] Session expired during keepalive — aborting")
                    return None
                last_keepalive = time.time()
                if time.time() - last_heartbeat > 480:
                    self._report(
                        "booking_no_availability",
                        f"follower: waiting for sentinel, {watched_min:.0f} min elapsed",
                        stage_for("slots_waiting"),
                    )
                    last_heartbeat = time.time()
                continue

            # Signal fired! Check why.
            watched_min = (time.time() - started) / 60
            if _sentinel["found"]:
                # SENTINEL FOUND SLOTS — fire /slots in a burst (1 captcha, staggered).
                # Retry up to 3x if ReCaptchaError (captcha rejected) — don't give up on first try.
                for burst_attempt in range(1, 4):
                    stagger = random.uniform(
                        SENTINEL_FOLLOWER_STAGGER_MIN,
                        SENTINEL_FOLLOWER_STAGGER_MAX,
                    )
                    logger.info(f"[Follower] SENTINEL SIGNAL: slots found! Firing /slots in "
                                f"{stagger:.1f}s (attempt {burst_attempt}/3, after "
                                f"{watched_min:.1f} min waiting)")
                    await asyncio.sleep(stagger)

                    # FIX (2026-10-28): refresh Schedule.jsp no Playwright antes de
                    # fire /slots. Se o follower esteve em keepalive numa página
                    # diferente (questionario/pedidos/home) durante 30+ min, a página
                    # do browser pode estar stale (JS context perdido). Recarregar
                    # Schedule.jsp garante que getSlots() funciona quando chamado.
                    if burst_attempt == 1:
                        page = getattr(self, "_pw_page", None)
                        if page is not None and not page.is_closed():
                            sched_url = (
                                f"{BASE_URL}/VistosOnline/Schedule.jsp"
                                f"?posto_id={posto}"
                            )
                            try:
                                logger.info(f"[Follower] Refreshing Schedule.jsp before /slots burst...")
                                await page.goto(
                                    sched_url,
                                    wait_until="domcontentloaded",
                                    timeout=30000,
                                )
                            except Exception as exc:
                                logger.warning(
                                    f"[Follower] Schedule.jsp refresh failed "
                                    f"({type(exc).__name__}: {str(exc)[:80]}) — "
                                    f"proceeding with stale page"
                                )

                    try:
                        slots = await self.step_get_slots(
                            pre_solved_captcha=first_token if burst_attempt == 1 else None
                        )
                    except TRANSPORT_ERRORS as exc:
                        logger.warning(f"[Follower] /slots burst attempt {burst_attempt}/3 failed "
                                       f"({type(exc).__name__}: {str(exc)[:80]})")
                        self._record_poll(burst_attempt, "XPORT-BURST", 0, 0)
                        if burst_attempt < 3:
                            await asyncio.sleep(2)
                            continue
                        return []
                    if slots:
                        logger.info(f"[Follower] /slots burst FOUND {len(slots)} date(s) on "
                                    f"attempt {burst_attempt}!")
                        self._record_poll(burst_attempt, "FOUND-BURST", len(slots), 0)
                        return slots
                    # Empty — could be ReCaptchaError (captcha rejected) or slots taken
                    if getattr(self, "_captcha_rejected", False):
                        self._captcha_rejected = False
                        logger.warning(f"[Follower] /slots burst attempt {burst_attempt}/3 — "
                                       f"captcha rejected, re-solving and retrying")
                        self._record_poll(burst_attempt, "RECAPTCHA-RETRY", 0, 0)
                        if burst_attempt < 3:
                            await asyncio.sleep(1)
                            continue
                        # STRIKE LOOP (portado do v3, 2026-11-05): 3 recusas seguidas sob
                        # stress — o momento é crítico (o sentinel JÁ viu vagas). Ativar o
                        # loop agressivo: refresh Schedule.jsp + novo captcha até 10 min.
                        if STRIKE_LOOP:
                            _strike_slots = await self._strike_loop_schedule("follower-burst")
                            if _strike_slots:
                                self._record_poll(
                                    burst_attempt, "FOUND-STRIKE", len(_strike_slots), 0
                                )
                                return _strike_slots
                            # Esgotado sem vagas (ou sessão morta) — nada mais a fazer aqui.
                            return []
                    else:
                        logger.warning(f"[Follower] /slots burst attempt {burst_attempt}/3 "
                                       f"returned empty — slots may have been taken")
                        self._record_poll(burst_attempt, "EMPTY-BURST", 0, 0)
                    return slots
                return []
            else:
                # SENTINEL DIED — try to re-elect. First to claim becomes new sentinel.
                if _sentinel["generation"] > my_gen:
                    my_gen = _sentinel["generation"]
                    logger.info(f"[Follower] Sentinel died, new sentinel already elected "
                                f"(gen {my_gen}) — continuing to wait")
                    continue
                claimed, my_gen = await _try_claim_sentinel(account_id)
                if claimed:
                    username = self.account.get("loginUsername", "?")
                    logger.info(f"[Follower→Sentinel] {username} claimed the sentinel role in "
                                f"re-election (gen {my_gen}) — switching to aggressive polling")
                    return await self._sentinel_watch(first_token, generation=my_gen)
                else:
                    logger.info(f"[Follower] Sentinel died, another follower claimed it "
                                f"(gen {my_gen}) — continuing to wait")
                    continue

    def _record_poll(self, poll: int, result: str, n_dates: int, elapsed_ms: int):
        """Append one observation to the slot-poll dataset.

        This file is the actual point of watch mode: a per-sample record of what /slots
        returned and exactly when, so "when do slots open" becomes something measured from
        our own observations. Timestamps are written in BOTH UTC and this host's local zone
        because the host runs Europe/Berlin while the consular post and the site do not —
        reading the resulting histogram in the wrong zone is the easiest way to land on a
        window that is hours off.
        """
        try:
            os.makedirs(os.path.dirname(SLOT_POLL_CSV), exist_ok=True)
            is_new = not os.path.exists(SLOT_POLL_CSV)
            now_utc = datetime.now(timezone.utc)
            now_local = now_utc.astimezone()
            with open(SLOT_POLL_CSV, "a", encoding="utf-8") as fh:
                if is_new:
                    fh.write(
                        "utc_iso,local_iso,local_tz,weekday_utc,hour_utc,minute_utc,"
                        "username,posto,poll_n,result,n_dates,elapsed_ms\n"
                    )
                fh.write(
                    f"{now_utc.isoformat(timespec='seconds')},"
                    f"{now_local.isoformat(timespec='seconds')},"
                    f"{now_local.tzname()},"
                    f"{now_utc.strftime('%a')},{now_utc.hour},{now_utc.minute},"
                    f"{self.account.get('loginUsername', '?')},"
                    f"{getattr(self, '_posto_id', self.consular_post_id)},"
                    f"{poll},{result},{n_dates},{elapsed_ms}\n"
                )
        except Exception as e:
            logger.warning(f"[Watch] Could not record poll sample: {e}")

    # =========================================================================
    # STEP 7: Select appointment and confirm
    # =========================================================================
    async def _retry_slots_same_session(self, why: str, deadline: float) -> Optional[list]:
        """Re-check /slots on the current logged-in session until slots come back, the
        session dies, or `deadline`. Returns slots, [] (gave up, session alive) or None
        (session dead)."""
        username = self.account.get("loginUsername", "?")
        tries = 0
        while time.time() < deadline:
            if getattr(self, "_session_dead", None):
                return None
            tries += 1
            wait = random.uniform(3.0, 6.0)
            logger.info(
                f"[Step 6] {username}: {why} — re-checking slots on the SAME session in "
                f"{wait:.1f}s (try {tries}, {max(0.0, (deadline - time.time()) / 60):.1f} min left)"
            )
            self._report("slots_retry_same_session", f"{why}, try {tries}",
                         stage_for("slots_solving"))
            await asyncio.sleep(wait)
            # a rejected / failed token must not be reused
            if getattr(self, "_captcha_rejected", False):
                self._slots_token = None
                self._captcha_rejected = False
            slots = await self.step_get_slots(pre_solved_captcha=None)
            if slots:
                logger.info(f"[Step 6] {username}: slots found on the same session "
                            f"(try {tries}) — no re-login needed")
                return slots
            if slots is None:
                if getattr(self, "_session_dead", None):
                    logger.warning(f"[Step 6] {username}: session died "
                                   f"({self._session_dead}) — a fresh login is needed")
                    return None
                self._slots_token = None  # captcha could not be solved — fresh one next
        logger.warning(f"[Step 6] {username}: no slots after {tries} same-session tries — "
                       f"ending this run")
        return []

    async def _booking_hammer(self, fire) -> Optional[object]:
        """HAMMER on ONE booking POST (one date+period): a transport error, a 5xx or a 200
        without any known marker is the overloaded origin choking at the highest-value moment
        — retry up to HAMMER_BOOKING_RETRIES times with backoff. Stops at once on success,
        on a refusal for this slot (taken / error page — the caller moves to the next slot),
        on 'identity already has an application', and on a 403."""
        resp = None
        booking_attempt = 0
        booking_site_parks = 0
        while booking_attempt < HAMMER_BOOKING_RETRIES:
            booking_attempt += 1
            resp = await fire()
            # SiteGate (2026-12-02): 5xx = site shedding load. Isolated hit -> short pause and
            # retry; site down -> park until the probe sees it back. Neither uses up an attempt.
            if (resp is not None and resp.status_code in SITE_DOWN_STATUSES
                    and booking_site_parks < SITE_DOWN_MAX_PARKS_PER_STEP):
                booking_site_parks += 1
                logger.warning(f"[Step 7a] Booking POST answered HTTP {resp.status_code} — SiteGate")
                if await self._wait_out_5xx("booking POST", resp.status_code):
                    booking_attempt -= 1
                    continue
            if resp is None:
                logger.warning(f"[Step 7a] Booking POST attempt {booking_attempt}/{HAMMER_BOOKING_RETRIES} "
                               f"returned no response — retrying")
            else:
                logger.debug(f"[Step 7a] Response status={resp.status_code} headers={dict(resp.headers)}")
                logger.debug(f"[Step 7a] Response body ({len(resp.text)} chars): {resp.text[:500]}")
                text = resp.text
                low = text.lower()
                if resp.status_code == 200 and any(
                        m in text for m in ("redireccionar", "frm_1", "MostrarPdf",
                                            "dirija-se ao consulado", "Imprima o formul")):
                    logger.info(f"[Step 7a] Booking confirmed on attempt "
                                f"{booking_attempt}/{HAMMER_BOOKING_RETRIES}")
                    break
                if resp.status_code == 200 and any(
                        s in low for s in ("já tem um pedido", "ja tem um pedido",
                                           "já existe", "ja existe")):
                    logger.error(f"[Step 7a] Booking refused — this identity already has an "
                                 f"application (attempt {booking_attempt}) — not retrying")
                    self._booking_terminal = True
                    break
                if resp.status_code == 200 and any(
                        s in low for s in ("já marcado", "ja marcado", "ocupado",
                                           "esgotad", "sem vagas", "erro", "error")):
                    logger.warning(f"[Step 7a] Booking refused for this slot "
                                   f"(attempt {booking_attempt}) — not retrying this slot")
                    break
                # Site-side 403 block: never retry, the WAF has ruled this request out
                if resp.status_code == 403:
                    logger.error("[Step 7a] 403 Forbidden — site-side block (BD/WAF), "
                                 "proxy not blamed — not retrying")
                    self._booking_terminal = True
                    break
                if resp.status_code != 200:
                    logger.warning(f"[Step 7a] Booking POST attempt {booking_attempt}/"
                                   f"{HAMMER_BOOKING_RETRIES} returned HTTP {resp.status_code} — retrying")
                else:
                    logger.warning(f"[Step 7a] Booking POST attempt {booking_attempt}/"
                                   f"{HAMMER_BOOKING_RETRIES} returned 200 without any known "
                                   f"success/failure marker — retrying")
            if booking_attempt < HAMMER_BOOKING_RETRIES:
                wait = self._hammer_backoff(booking_attempt)
                logger.info(f"[Step 7a] Booking hammer backing off {wait:.2f}s before retry")
                await asyncio.sleep(wait)
        return resp

    async def step_book_appointment(self, slots: list) -> bool:
        logger.info("[Step 7] Booking appointment...")
        if not slots:
            return False

        today = datetime.now().date()
        valid_slots = []
        for entry in slots:
            try:
                slot_date = datetime.strptime(entry["date"], "%Y-%m-%d").date()
                if slot_date >= today and entry.get("periods"):
                    valid_slots.append(entry)
            except (KeyError, ValueError):
                continue

        if not valid_slots:
            logger.warning("[Step 7] No valid future slots with available periods")
            self._report(
                "booking_no_availability",
                "no-valid-future-slots",
                stage_for("slots_waiting"),
            )
            return False

        valid_slots.sort(key=lambda x: x["date"])

        # FIX (análise 2026-10-26): seleção preferencial configurável. Antes era fixo:
        # valid_slots[0] (data mais próxima) + periods[0] (primeiro período). Agora:
        #   1. filtra por janela de datas (PREFERRED_DATE_FROM/TO) se configurada
        #   2. dentro da janela (ou de todas), prefere período cujo description bata com
        #      PREFERRED_PERIOD_DESC (ex: "11-12" para horário do meio-dia)
        #   3. sem preferência configurada -> comportamento antigo exato ([0]/[0])
        candidates = valid_slots
        if PREFERRED_DATE_FROM:
            candidates = [e for e in candidates if e["date"] >= PREFERRED_DATE_FROM]
        if PREFERRED_DATE_TO:
            candidates = [e for e in candidates if e["date"] <= PREFERRED_DATE_TO]
        if not candidates:
            # janela de preferência sem vagas -> cai em todas as vagas (não perde o run)
            logger.warning(
                "[Step 7] Nenhuma vaga na janela preferida — usando todas as datas"
            )
            candidates = valid_slots

        # FIX (2026-12-03): every (date, period) option, in booking order, instead of only the
        # first one. Preferred-period options first (when PREFERRED_PERIOD_DESC is set), then
        # the rest; earliest date first inside each group.
        preferred_pairs: List[tuple] = []
        other_pairs: List[tuple] = []
        for e in candidates:
            for p in e.get("periods") or []:
                if not isinstance(p, dict) or p.get("id") is None:
                    continue
                if PREFERRED_PERIOD_DESC and PREFERRED_PERIOD_DESC in str(
                        p.get("description", "")).lower():
                    preferred_pairs.append((e, p))
                else:
                    other_pairs.append((e, p))
        if not PREFERRED_PERIOD_DESC:
            preferred_pairs, other_pairs = other_pairs, []
        # Spread a burst of accounts over the first few options (stable per username), then
        # fall back through everything else in order.
        if BOOKING_SPREAD and len(preferred_pairs) > 1:
            span = min(BOOKING_SPREAD_TOP, len(preferred_pairs))
            uname = str(self.account.get("loginUsername", ""))
            import hashlib
            offset = int(hashlib.md5(uname.encode()).hexdigest(), 16) % span
            head = preferred_pairs[:span]
            preferred_pairs = head[offset:] + head[:offset] + preferred_pairs[span:]
        slot_order = (preferred_pairs + other_pairs)[:BOOKING_MAX_SLOT_TRIES]
        if not slot_order:
            logger.warning("[Step 7] No (date, period) option to book")
            self._report("booking_no_availability", "no-periods", stage_for("booking"))
            return False
        logger.info(
            "[Step 7] Booking order: "
            + ", ".join(f"{e['date']} {p.get('description', p.get('id'))}"
                        for e, p in slot_order)
        )

        posto_id = getattr(self, "_posto_id", self.consular_post_id)
        book_url = f"{BASE_URL}/VistosOnline/SubmeterVistoCriaPDF"
        book_data: Dict[str, str] = {}
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/VistosOnline/Schedule.jsp?posto_id={posto_id}",
            # The one booking capture we have sends this, and a JSP is free to branch on it. This
            # request runs once, at the only moment that matters, so it matches the known-good
            # capture exactly. (/slots sends it too now — see the note there.)
            "X-Requested-With": "XMLHttpRequest",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
        }

        # HAMMER on the booking POST (v4 fusion — portado do Code B): a transport error or a
        # 5xx is NOT a slot taken — it is the overloaded origin choking on its own
        # /SubmeterVistoCriaPDF handler at the exact moment a slot opened, which is the single
        # highest-value moment in the run. Retry up to HAMMER_BOOKING_RETRIES times with
        # backoff + jitter before declaring failure. A 200 with "já marcado" /
        # booking_confirmed markers is terminal — never retried, because the slot resource
        # is one-seat.
        page = getattr(self, "_pw_page", None)

        async def _fire_booking_post() -> Optional[object]:
            """One attempt at the booking POST. Returns the response object on any HTTP
            completion, or None on a transport error / Playwright evaluation failure."""
            # Prefer the live page: the booking POST then rides the exact session the WAF
            # just handshook with (same cookies, same TLS, same JS context), which is how
            # the partner's HAR-derived implementation issues it.
            if page is not None and not page.is_closed():
                try:
                    body = urlencode(book_data)
                    inpage = await page.evaluate(
                        """
                        async ([posto, body]) => {
                            const r = await fetch('/VistosOnline/SubmeterVistoCriaPDF?posto_id=' +
                                                  encodeURIComponent(posto), {
                                method: 'POST',
                                headers: {
                                    'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                                    'X-Requested-With': 'XMLHttpRequest',
                                },
                                body: body,
                                credentials: 'same-origin',
                            });
                            return {status: r.status, body: await r.text()};
                        }
                        """,
                        [str(posto_id), body],
                    )
                    logger.info(
                        f"[Step 7a] Booking via live page: HTTP {inpage.get('status')} "
                        f"({len(inpage.get('body') or '')} chars)"
                    )
                    return _InPageResponse(
                        inpage.get("status", 0), inpage.get("body") or ""
                    )
                except Exception as exc:
                    logger.warning(
                        f"[Step 7a] In-page booking failed ({type(exc).__name__}: {exc}) "
                        f"— falling back to the session client"
                    )
            # Fallback: curl_cffi session POST
            try:
                return self.session.post(
                    book_url, data=book_data, headers=headers,
                    params={"posto_id": posto_id},
                )
            except TRANSPORT_ERRORS as exc:
                logger.warning(f"[Step 7a] Booking POST transport error: "
                               f"{type(exc).__name__}: {str(exc)[:120]}")
                return None
            except Exception as exc:
                logger.warning(f"[Step 7a] Booking POST error: "
                               f"{type(exc).__name__}: {str(exc)[:120]}")
                return None

        def _is_success_text(text: str) -> bool:
            return any(m in text for m in ("redireccionar", "frm_1", "MostrarPdf",
                                           "dirija-se ao consulado", "Imprima o formul"))

        def _has_application_text(text: str) -> bool:
            # The IDENTITY already holds an application — no other slot will change that.
            t = text.lower()
            return any(s in t for s in ("já tem um pedido", "ja tem um pedido",
                                        "já existe", "ja existe"))

        def _slot_refused_text(text: str) -> bool:
            # This slot is gone (period full / taken) or the server refused it with an error
            # page — another date/period may still work.
            t = text.lower()
            return any(s in t for s in ("já marcado", "ja marcado", "ocupado",
                                        "esgotad", "sem vagas", "erro", "error"))

        resp = None
        selected_date_raw = selected_date_slash = ""
        period_id: Any = None
        for slot_idx, (sel_entry, sel_period) in enumerate(slot_order, 1):
            selected_date_raw = sel_entry["date"]
            selected_date_slash = selected_date_raw.replace("-", "/")
            period_id = sel_period["id"]
            period_desc = sel_period.get("description", "")
            book_data.clear()
            book_data.update({
                "lang": self.language,
                "txtHuman": "",
                "back": "",
                "f_date_c": selected_date_slash,
                "cmbPeriodo": str(period_id),
            })
            logger.info(
                f"[Step 7] Selected: {selected_date_slash} period {period_id} ({period_desc}) "
                f"— slot {slot_idx}/{len(slot_order)}"
            )
            self._report("date_selected", selected_date_slash, stage_for("booking"))
            self._report("period_selected", str(period_id), stage_for("booking"))
            self._report("booking_submit", selected_date_slash, stage_for("booking"))
            logger.debug(
                f"[Step 7a] Book URL={book_url}?posto_id={posto_id} body={book_data}"
            )
            resp = await self._booking_hammer(_fire_booking_post)
            if resp is None or resp.status_code != 200:
                break  # transport failure / 403 / HTTP error — handled below as before
            text = resp.text
            if _is_success_text(text) or _has_application_text(text):
                break
            if _slot_refused_text(text) and slot_idx < len(slot_order):
                snippet = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text))[:160]
                logger.warning(
                    f"[Step 7a] Slot {selected_date_slash} {period_desc} refused "
                    f"({snippet!r}) — trying the next date/period at once"
                )
                self._report("booking_slot_refused",
                             f"{selected_date_slash} {period_desc}", stage_for("booking"))
                continue
            break

        if resp is None:
            logger.error("[Step 7a] Booking POST returned no response after HAMMER — transport-level "
                         "failure on every attempt")
            self._report("booking_failed", "hammer-exhausted-no-response", stage_for("booking"))
            return False

        if resp.status_code == 403:
            # Site-side verdict, not a proxy fault — see the note in step_login. Reporting
            # proxy health here permanently retired good rows for a block the origin would
            # have issued to any client with this request shape.
            logger.error(
                "[Step 7a] 403 Forbidden — site-side block (BD/WAF), proxy not blamed"
            )
            self._report("booking_failed", "http 403", stage_for("booking"))
            return False
        if resp.status_code != 200:
            logger.error(f"[Step 7a] Booking POST failed: {resp.status_code}")
            self._report(
                "booking_failed", f"http {resp.status_code}", stage_for("booking")
            )
            return False

        resp_text = resp.text
        # The success page is a self-submitting redirect to the PDF: it defines redireccionar(),
        # arms setTimeout(...,1500) and submits frm_1. 'MostrarPdf' does appear, but only inside a
        # commented-out window.open line — matching on that alone would break the moment someone
        # tidies the comment. Accept any of the three real markers.
        markers = [
            m
            for m in (
                "redireccionar",
                "frm_1",
                "MostrarPdf",
                "dirija-se ao consulado",
                "Imprima o formul",
            )
            if m in resp_text
        ]
        booking_confirmed = bool(markers)

        # The server states the booked appointment in words: "Imprima o formulário e dirija-se ao
        # consulado escolhido no dia 2026/09/21 11-12". That sentence is the strongest confirmation
        # available — it is the server telling us the date and period it actually reserved, rather
        # than us echoing back what we asked for. Read it and check it against our request.
        confirmed_date = confirmed_period = None
        m = re.search(r"no dia\s+(\d{4}/\d{2}/\d{2})\s*([\d\-]+)?", resp_text)
        if m:
            confirmed_date, confirmed_period = m.group(1), (m.group(2) or "").strip()
            logger.info(
                f"[Step 7a] Server confirms the appointment: {confirmed_date} {confirmed_period}"
            )
            if confirmed_date != selected_date_slash:
                logger.warning(
                    f"[Step 7a] Server booked {confirmed_date}, we asked for "
                    f"{selected_date_slash} — reporting the server's answer"
                )

        if booking_confirmed:
            logger.info(
                f"[Step 7a] Booking confirmed! Server is redirecting to the PDF "
                f"(markers: {markers})"
            )
        elif "erro" in resp_text.lower() or "error" in resp_text.lower():
            logger.error("[Step 7a] Booking returned error page")
            self._report("booking_failed", "error page", stage_for("booking"))
            return False
        else:
            logger.warning(
                "[Step 7a] Unexpected response (no MostrarPdf found). Trying PDF anyway..."
            )

        await self._human_delay(1.5, 2.5)  # matches the site's own setTimeout(1500)

        pdf_url = f"{BASE_URL}/VistosOnline/MostrarPdf"
        pdf_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
            # frm_1 lives on the SubmeterVistoCriaPDF response, so that page is the referrer
            # the browser would send — not Schedule.jsp.
            "Referer": f"{BASE_URL}/VistosOnline/SubmeterVistoCriaPDF?posto_id={posto_id}",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        pdf_resp = self.session.get(pdf_url, headers=pdf_headers)
        logger.debug(
            f"[Step 7b] PDF response status={pdf_resp.status_code} headers={dict(pdf_resp.headers)} "
            f"size={len(pdf_resp.content)}b first20={pdf_resp.content[:20]}"
        )
        if pdf_resp.status_code != 200:
            logger.error(f"[Step 7b] PDF download failed: {pdf_resp.status_code}")
            if booking_confirmed:
                self._report(
                    "booking_success",
                    json.dumps(
                        {
                            "pdfUrl": None,
                            "date": confirmed_date or selected_date_slash,
                            "period": confirmed_period or period_id,
                        }
                    ),
                    stage_for("completed"),
                )
                return True
            self._report("booking_failed", "pdf download failed", stage_for("booking"))
            return False

        content_type = pdf_resp.headers.get("content-type", "").lower()
        content = pdf_resp.content
        is_pdf = (
            "pdf" in content_type
            or "octet-stream" in content_type
            or content[:5] == b"%PDF-"
        )

        if is_pdf and len(content) > 100:
            pdf_dir = os.path.join(WORKING_DIR, "PDFs")
            os.makedirs(pdf_dir, exist_ok=True)
            pdf_path = os.path.join(
                pdf_dir, f"appointment_{selected_date_raw}_p{period_id}.pdf"
            )
            with open(pdf_path, "wb") as f:
                f.write(content)
            logger.info(f"[Step 7b] PDF saved: {pdf_path} ({len(content)} bytes)")
            # pdfUrl is intentionally the real MostrarPdf endpoint (same shape/host the
            # dashboard's pdfUrl allowlist accepts — see route.ts sanitizePdfUrl), not a
            # local file path, matching what main-human's booking_success detail carries.
            self._report(
                "booking_success",
                json.dumps(
                    {
                        "pdfUrl": pdf_url,
                        "date": confirmed_date or selected_date_slash,
                        "period": confirmed_period or period_id,
                    }
                ),
                stage_for("completed"),
            )
            # DIA D: Telegram alert
            if dia_d_kit:
                dia_d_kit.alert_booking_confirmed(
                    self.account.get("loginUsername", "?"),
                    confirmed_date or selected_date_slash,
                    str(confirmed_period or period_id),
                    pdf_path if 'pdf_path' in dir() else '',
                )
            # CENTRAL (2026-12-03): booking -> signal server's Bookings list
            try:
                central_record_booking(
                    self.account.get("loginUsername", "?"),
                    confirmed_date or selected_date_slash,
                    str(confirmed_period or period_id),
                    str(self.consular_post_id),
                    pdf=True,
                )
            except Exception:
                logger.debug("[silent] central_record_booking :: Exception")
            # FIX (2026-10-29): registar agendamento no histórico do dashboard (CSV export)
            try:
                import dashboard as _dash
                _dash.record_booking(
                    username=self.account.get("loginUsername", "?"),
                    date=confirmed_date or selected_date_slash,
                    period=str(confirmed_period or period_id),
                    pdf_path=pdf_path,
                    posto_id=str(self.consular_post_id),
                    account_id=self.account.get("id"),
                )
            except Exception:
                pass
            return True
        else:
            logger.warning(
                f"[Step 7b] Response doesn't look like a PDF. Content-Type: {content_type}, Size: {len(content)}"
            )
            if booking_confirmed:
                self._report(
                    "booking_success",
                    json.dumps(
                        {
                            "pdfUrl": None,
                            "date": selected_date_slash,
                            "period": period_id,
                        }
                    ),
                    stage_for("completed"),
                )
                try:
                    central_record_booking(
                        self.account.get("loginUsername", "?"), selected_date_slash,
                        str(period_id), str(self.consular_post_id), pdf=False,
                    )
                except Exception:
                    logger.debug("[silent] central_record_booking :: Exception")
                return True
            self._report("booking_failed", "not-a-pdf response", stage_for("booking"))
            return False

    # =========================================================================
    # FULL FLOW
    # =========================================================================
    async def run(self) -> bool:
        username = self.account.get("loginUsername")
        logger.info(
            f"\n{'=' * 60}\n  VISA API BOT v3 — Starting for {username}\n"
            f"  Consulate: {self.consular_post_id}\n{'=' * 60}\n"
        )
        flow_start = time.time()
        step_times: Dict[str, float] = {}
        is_scout_account = bool(self.account.get("is_scout", False))

        try:
            # FIX (2026-11-26): "bot login before slot open, the ip is blocked" — a login
            # this far ahead of the real slot-open moment now gets the IP blocked outright.
            # Followers (real accounts) can no longer warm a session while waiting; they
            # must not touch the network AT ALL until a scout's signal confirms slots are
            # open right now. Only active when CONCURRENCY_SCOUT > 0 (i.e. a scout setup is
            # actually in use) — with no scouts configured, every account still runs
            # independently exactly as before.
            if not is_scout_account and CONCURRENCY_SCOUT > 0 and FOLLOWER_WAIT_LOGGED_IN:
                # FIX (2026-12-02): wait-logged-in mode — log in FOLLOWER_LOGIN_LEAD_MINUTES
                # before slot-open (not hours ahead, which got IPs blocked on 2026-11-26), then
                # hold on the Questionário (see step_fill_formulario) until the signal. If the
                # signal is already "1", start right away.
                lead_s = self._seconds_until_open() - FOLLOWER_LOGIN_LEAD_MINUTES * 60
                if lead_s > 0 and not await _slots_signaled():
                    login_at = datetime.now() + timedelta(seconds=lead_s)
                    logger.info(
                        f"[Follower] {username}: wait-logged-in mode — login starts "
                        f"{FOLLOWER_LOGIN_LEAD_MINUTES:.0f} min before "
                        f"{SLOT_OPEN_HOUR:02d}:{SLOT_OPEN_MINUTE:02d} {SLOT_OPEN_TZ} "
                        f"(in {lead_s / 60:.1f} min, ~{login_at:%H:%M:%S} local); "
                        f"earlier if the signal backend goes to 1"
                    )
                    self._report(
                        "awaiting_login_window",
                        f"login in {lead_s / 60:.1f} min, then hold logged in for the signal",
                        stage_for("slots_waiting"),
                    )
                    _login_deadline = time.time() + lead_s
                    while time.time() < _login_deadline:
                        if await _slots_signaled():
                            logger.info(f"[Follower] {username}: signal already 1 — "
                                        f"logging in now")
                            break
                        await asyncio.sleep(min(SIGNAL_POLL_INTERVAL_SECONDS,
                                                max(0.1, _login_deadline - time.time())))
                logger.info(f"[Follower] {username}: starting login now (will hold logged "
                            f"in on the Questionário until the signal)")
            elif not is_scout_account and (CONCURRENCY_SCOUT > 0 or WAIT_SIGNAL_BEFORE_LOGIN):
                logger.info(
                    f"[Follower] {username}: holding BEFORE login — no network activity "
                    f"to the visa site until the signal backend ({SIGNAL_STATUS_URL}) "
                    f"confirms slots are open"
                    + ("" if CONCURRENCY_SCOUT > 0 else " (WAIT_SIGNAL_BEFORE_LOGIN, no local scouts)")
                )
                self._report(
                    "awaiting_scout_signal",
                    "idle before login — waiting for the signal backend to go to 1",
                    stage_for("slots_waiting"),
                )
                # FIX (2026-11-26, correction): polls the EXTERNAL backend a scout's find
                # POSTs to (SIGNAL_STATUS_URL) rather than an in-process asyncio.Event — a
                # follower may well be a separate process/machine from the scout that
                # finds the slot, and an in-process event would just never fire there.
                await _wait_for_backend_signal(f"{username} (follower)")
                logger.info(
                    f"[Follower] {username}: backend signal received — starting login now"
                )

            # Log in from a real browser when HYBRID_LOGIN is on. The HTTP path sends a payload
            # byte-identical to the one a working reference session sends (username, password,
            # language, rgpd=Y, captchaResponse — verified against a capture of the partner's
            # live login XHR), and still draws http-403 bd-blocks on the POST while the GET of
            # the same page succeeds. What it cannot reproduce is the client-side half: this
            # origin's bot-detection sets its cookie from JavaScript, and the partner's console
            # names the consequence directly — "Nenhum cookie DataDome encontrado. O proxy pode
            # ser banido." A curl_cffi client runs no JS, so it never holds that cookie. The
            # browser does, and step_hybrid_login hands its cookies back to self.session.
            t = time.time()
            logged_in = False
            _metrics_record("login", "start")
            # FIX (análise 2026-10-26): quando o híbrido JÁ falhou numa tentativa anterior
            # desta conta (WAF recusou o navegador daquela saída), pular direto ao HTTP.
            # Cada retry híbrido inútil custava ~90s + 1 captcha. (A marca é module-level
            # no set _hybrid_failed_accounts: cada tentativa cria um VisaAPIBot NOVO,
            # então um atributo de instância nunca sobrevive entre tentativas.)
            # FIX (2026-12-03): only skip the browser when the pure-HTTP path will actually
            # run instead. With HTTP_FALLBACK_AFTER_HYBRID=0 (the default) skipping it meant
            # NO login at all — one 403 on an account made every later attempt of it fail in
            # ~1s for the rest of the process (login 1/195 after the 11:49 restart). The 403
            # was the exit IP's verdict; the next attempt is on a different proxy anyway.
            _skip_hybrid = (
                HYBRID_LOGIN
                and HTTP_FALLBACK_AFTER_HYBRID
                and HTTP_LOGIN_AFTER_HYBRID_FAIL
                and self.account.get("loginUsername") in _hybrid_failed_accounts
            )
            if _skip_hybrid:
                logger.info(
                    "[Login] Híbrido já falhou nesta conta — indo direto ao HTTP puro"
                )
            if HYBRID_LOGIN and not _skip_hybrid:
                try:
                    logged_in = await self.step_hybrid_login()
                except Exception as exc:
                    logger.warning(
                        f"[Login] Hybrid login raised "
                        f"{type(exc).__name__}: {str(exc)[:120]} — falling back to HTTP"
                    )
                if not logged_in:
                    logger.warning(
                        "[Login] Hybrid login did not succeed — falling back to HTTP"
                    )
                    # FIX (análise 2026-10-26): cada run de hoje no Windows começou com o
                    # híbrido ~2min (403 do site) e só logou no fallback HTTP — o retry
                    # inteiro do híbrido custa 1 captcha + ~90s inúteis quando o WAF já
                    # recusou o navegador desta saída. HTTP_LOGIN_AFTER_HYBRID_FAIL=1
                    # (default) NÃO faz retry híbrido nas tentativas seguintes desta
                    # conta: a 1ª falha já provou o veredicto do WAF para este IP/perfil,
                    # as próximas tentativas vão DIRETO no HTTP puro (que logou 1ª nas
                    # contas de hoje). 0 volta ao comportamento antigo.
                    # FIX (2026-10-28): só marcar a conta como hybrid-failed quando
                    # há evidência REAL de bloqueio do WAF/site (403 no POST /login,
                    # setado em _log_login_resp -> self._hybrid_block_evidence). Antes
                    # a marcação acontecia em qualquer falha do híbrido — incluindo o
                    # bug do duplo submit (corrigido) que fazia o fetch in-page gastar o
                    # token reCAPTCHA duas vezes, e falhas de transporte/proxy. Essas
                    # falhas não provam nada sobre o veredicto do WAF para esta saída,
                    # e marcar prematuramente fazia as próximas tentativas irem direto
                    # ao HTTP puro sem dar chance ao híbrido numa saída limpa.
                    if HTTP_LOGIN_AFTER_HYBRID_FAIL and getattr(self, "_hybrid_block_evidence", False):
                        _hybrid_failed_accounts.add(self.account.get("loginUsername"))
            if not logged_in:
                if HYBRID_LOGIN and not HTTP_FALLBACK_AFTER_HYBRID:
                    # See HTTP_FALLBACK_AFTER_HYBRID above: a pure-HTTP login can't pass
                    # bd.js on this site, so don't waste a connection proving that again —
                    # fail this attempt cleanly and let the worker rotate the proxy.
                    logger.warning(
                        "[Login] Hybrid (real browser) login failed — not falling back to "
                        "pure HTTP (it can't pass bd.js); failing this attempt"
                    )
                    _metrics_record("login", "fail")
                    try:
                        if dia_d_kit:
                            dia_d_kit.record_login_attempt(False)
                    except Exception:
                        pass
                    return False
                if not await self.step_load_login_page():
                    _metrics_record("login", "fail")
                    # DIA-D P10: telemetria de login (chip "Login" no dashboard)
                    try:
                        if dia_d_kit:
                            dia_d_kit.record_login_attempt(False)
                    except Exception:
                        pass
                    return False
                step_times["Step1_LoginPage"] = round(time.time() - t, 2)
                t = time.time()
                if not await self.step_login():
                    _metrics_record("login", "fail")
                    # DIA-D P10: telemetria de login
                    try:
                        if dia_d_kit:
                            dia_d_kit.record_login_attempt(False)
                    except Exception:
                        pass
                    return False
            _metrics_record("login", "ok")
            # DIA-D P10: telemetria de login (cobre o caminho híbrido e o HTTP puro)
            try:
                if dia_d_kit:
                    dia_d_kit.record_login_attempt(True)
            except Exception:
                pass
            step_times["Step2_Login+CAPTCHA"] = round(time.time() - t, 2)
            report_status(self.account.get("id"), "LOGGED_IN")

            # step_edit_profile() is deliberately NOT called. It POSTed /VistosOnline/editProfile
            # with traveldoc = the dashboard's passportNo on every run of every account, while the
            # server already holds a registered document (profile dumps show e.g. traveldoc
            # "PA459768+", every other field disabled) — so whenever the two disagreed it rewrote
            # the account's travel document, which the Formulario then echoes back as readonly f14.
            # It also spent one captcha per run. The partner's working flow has no editProfile,
            # no profile.jsp and no /Pedidos step at all: the application is created fresh each run
            # by Formulario -> ScheduleController. Kept as a method for reference only.

            # Preferred path: open Schedule.jsp directly. These accounts already hold a
            # registered application, so re-submitting the Formulario is refused outright
            # ("já tem um pedido registado com agendamento futuro") and the server hands back the
            # form again at a .../ScheduleController URL — which older code read as success.
            # Schedule.jsp is where the site itself says to go to set or change the date.
            # The Schedule page cannot be entered cold (a direct navigation is redirected to
            # /VistosOnline/), and Pedidos listed no existing application on any account we tried,
            # so the shortcut that used to sit here only ever cost ~70s per session before falling
            # through. Now that the applicant-identity fix lets the application be accepted, the
            # normal flow is the flow.
            # FIX (análise 2026-10-26): o captcha pré-resolvido era comprado AQUI, em
            # paralelo com o Formulário, e depois SEMPRE descartado ("Discarding pre-solved
            # token") — 1 captcha pago e jogado fora em CADA run, porque o token envelhece
            # (60-120s) contra a validação de ~2min do reCAPTCHA e um token velho pode custar
            # a resposta inteira do /slots. Agora: só se compra captcha DEPOIS de aterrissar
            # em Schedule.jsp (como o run de referência faz: minta depois de aterrissar,
            # usa ~9s depois). Economia: 1 captcha (~$0.002) + a thread paralela por run.
            # Em watch mode isso também elimina a corrida do token velho contra o poll #1.
            #
            # step_questionnaire() is deliberately NOT called. It walked the whole
            # QuestNextQuestion chain over curl_cffi, and step_fill_formulario() then walks
            # the SAME chain again inside the browser — two answer trails for one application,
            # laid down by two clients with different TLS and header fingerprints against a
            # server that accumulates them per session. The browser pass is the one whose
            # result we use, so the HTTP pass was pure risk. Kept as a method for reference.
            t = time.time()
            _metrics_record("formulario", "start")
            if not await self.step_fill_formulario():
                _metrics_record("formulario", "fail")
                return False
            _metrics_record("formulario", "ok")
            step_times["Step4-5_Formulario"] = round(time.time() - t, 2)

            # --- SESSION WARMING GATE (v4 fusion — portado do Code B) ------------------
            # FIX (2026-10-28): Scouts NÃO esperam — começam a pollar /slots IMEDIATAMENTE
            # após login + formulário. O user quer que os scouts perguntem ao servidor se
            # há vagas a partir de AGORA, não esperem pelo SLOT_OPEN_HOUR.
            #
            # Followers com FORM_HOLD_MODE: o warming acontece IMPLICITAMENTE durante o form
            # hold (a sessão é mantida viva pelos keepalives). Skip redundante.
            #
            # Followers sem FORM_HOLD_MODE: warming original (espera até SLOT_OPEN_HOUR).
            # FIX (2026-11-26): when CONCURRENCY_SCOUT > 0, a follower only ever reaches
            # this line AFTER already being woken by a scout's real "slots are open now"
            # signal (see the pre-login wait above) — waiting again for SLOT_OPEN_HOUR
            # here would be redundant at best and wrong at worst (the clock-based hour is
            # not what confirmed slots are open; the scout's actual poll result is).
            hold_is_actually_warming = CONCURRENCY_SCOUT > 0 or (
                (WAIT_SIGNAL_BEFORE_LOGIN or WAIT_SIGNAL_LOGGED_IN) and not is_scout_account)
            if not is_scout_account and not hold_is_actually_warming:
                t = time.time()
                warm_ok = await self._warm_session_until_open()
                step_times["Step5b_SessionWarm"] = round(time.time() - t, 2)
                if not warm_ok:
                    logger.error(f"[Warm] Session died during warming for {username} — "
                                 f"the outer retry will rebuild with a fresh login")
                    _metrics_record("slots", "fail")
                    return False
            elif is_scout_account:
                logger.info(f"[Scout] {username}: skip warming — polling /slots immediately")
            elif hold_is_actually_warming:
                logger.info(
                    f"[Follower] {username}: skip warming — slots already confirmed open "
                    f"by the signal (before login, or during the logged-in hold)"
                )

            # Token do /slots mintado AGORA (pós-Schedule.jsp do step_fill_formulario),
            # fresquinho — nada de pré-resolvido para descartar.
            t = time.time()
            first_token = None
            # FIX (2026-11-26): under the scout/backend setup (CONCURRENCY_SCOUT > 0),
            # EVERY account — scout or follower — now does a single one-shot /slots check
            # here, regardless of the global SLOT_WATCH setting. Scouts no longer sit on
            # Schedule.jsp watching/reloading (that's the "wait in the calendar page" the
            # site no longer tolerates this early) — a scout with no slots just lets this
            # run end and process_single_account's scout branch starts an entirely fresh
            # run SCOUT_RETRY_DELAY_SECONDS later. Followers skip _watch_for_slots()/
            # _follower_watch() too — those wait on the in-process _sentinel event, which
            # never fires for a follower that is a separate process from the scout; a
            # follower only ever gets here AFTER the backend already confirmed slots are
            # open (see the pre-login wait above), so there's nothing left to watch for —
            # just solve the captcha and ask once. The old long-watch path
            # (_watch_for_slots) is untouched for CONCURRENCY_SCOUT==0 (no scouts in play —
            # every account is still its own independent watcher as before).
            # SCOUT_WATCH (2026-12-04): scouts stay logged in on Schedule.jsp and watch
            # (sentinel) instead of one check per login. Real accounts are unchanged.
            _scout_watch = is_scout_account and SCOUT_WATCH
            if (not SLOT_WATCH or CONCURRENCY_SCOUT > 0) and not _scout_watch:
                # Sem watch: o step_get_slots resolve sozinho se pre_solved_captcha=None.
                slots = await self.step_get_slots(pre_solved_captcha=None)
                # STRIKE LOOP (portado do v3, 2026-11-05): ReCaptchaError sob stress →
                # refresh do Schedule.jsp + novo captcha em loop até 10 min, em vez de
                # desistir na primeira recusa.
                if (
                    STRIKE_LOOP
                    and not slots
                    and getattr(self, "_captcha_rejected", False)
                ):
                    slots = await self._strike_loop_schedule("no-watch")
                # FIX (2026-12-03): a REAL account only gets here after the signal said slots
                # are open, on a live logged-in Schedule.jsp. One failed check (captcha solver
                # error, empty answer under the rush) used to end the run -> a full re-login.
                # Keep retrying on the SAME session; only a genuinely dead session ends it.
                if (not slots and not is_scout_account
                        and not getattr(self, "_session_dead", None)
                        and SAME_SESSION_SLOTS_MINUTES > 0):
                    slots = await self._retry_slots_same_session(
                        "no slots on the first check",
                        time.time() + SAME_SESSION_SLOTS_MINUTES * 60)
            else:
                # Com watch: a primeira poll resolve o captcha dela no _solve_captcha_
                # for_slots interno (age < TTL) — ver _watch_for_slots.
                slots = await self._watch_for_slots(first_token=first_token)
            _metrics_record("slots", "start")
            if slots is None:
                _metrics_record("slots", "fail")
                return False
            _metrics_record("slots", "ok")
            step_times["Step6_Slots+CAPTCHA"] = round(time.time() - t, 2)

            if slots:
                # FIX (2026-10-28): Scout pattern — contas scout (is_scout=True) só
                # sondam /slots e signalizam os followers. NÃO chamam step_book_appointment
                # — a conta scout é descartável, não deve agendar. Os followers (contas
                # reais) é que vão disparar /slots + agendar em burst.
                # FIX (2026-11-26): the signal now fires HERE directly — scouts bypass
                # _sentinel_watch entirely (one-shot check above), so that's no longer
                # where it used to get sent from. Also pings the external backend
                # (SIGNAL_ACCEPT_URL) via the same call, for anything outside this
                # process (e.g. the Chrome extension) waiting on it.
                if self.account.get("is_scout", False):
                    _signal_slots_found(slots)
                    logger.info(f"[Scout] {username} (SCOUT) found {len(slots)} slots and "
                                f"signaled followers — scout done, NOT booking (descartável)")
                    self._report(
                        "scout_done",
                        f"found {len(slots)} slots, signaled followers, scout complete (no booking)",
                        stage_for("completed"),
                    )
                    report_status(self.account.get("id"), "COMPLETED")
                    # Scouts não marcam CSV como "sucesso" — não agendaram, podem ser reusados
                    # noutro run. (Apenas contas que efetivamente agendam são marcadas.)
                    return True  # scout considera-se "sucesso" (cumpriu o seu papel)
                t = time.time()
                _metrics_record("booking", "start")
                self._booking_terminal = False
                result = await self.step_book_appointment(slots)
                # FIX (2026-12-03): every offered slot was refused — the session is still
                # logged in on Schedule.jsp, so fetch fresh slots and book again HERE instead
                # of ending the run and logging in from scratch (minutes lost mid-race).
                same_session_deadline = time.time() + SAME_SESSION_SLOTS_MINUTES * 60
                while (not result and not self._booking_terminal
                       and not is_scout_account
                       and time.time() < same_session_deadline):
                    logger.warning(
                        f"[Step 7] {username}: booking refused on every slot — fetching "
                        f"fresh slots on the SAME session (no re-login)"
                    )
                    slots = await self._retry_slots_same_session(
                        "booking refused", same_session_deadline)
                    if not slots:
                        break
                    result = await self.step_book_appointment(slots)
                _metrics_record("booking", "ok" if result else "fail")
                step_times["Step7_Booking"] = round(time.time() - t, 2)
                total = round(time.time() - flow_start, 2)
                logger.info(f"\nTIMING for {username} — Total: {total}s")
                for step_name, duration in step_times.items():
                    logger.info(f"  {step_name}: {duration}s")
                if result:
                    report_status(self.account.get("id"), "COMPLETED")
                return result
            else:
                logger.warning("No slots available. Will need to retry when they open.")
                return False

        except (CaptchaBlockedError, AlreadyBookedError):
            raise
        except (
            httpx.ProxyError,
            httpx.ConnectError,
            httpx.ConnectTimeout,
            curl_exceptions.ProxyError,
            curl_exceptions.ConnectionError,
            curl_exceptions.ConnectTimeout,
        ) as e:
            logger.error(f"Proxy error for {username}: {type(e).__name__}: {e}")
            self._report_proxy_health(False, f"proxy error: {type(e).__name__}")
            return False
        except TRANSPORT_ERRORS as e:
            # Timeouts and mid-flight disconnects: the path broke, but unlike a failure to
            # connect at all this does not identify the exit node as bad. Proxy.healthy is a
            # latch a human has to clear in the dashboard, so do NOT set it here — a few
            # seconds of packet loss must not permanently retire a working row.
            logger.error(
                f"Transport error for {username}: {type(e).__name__}: {str(e)[:120]}"
            )
            return False
        except PlaywrightError as e:
            # The Formulario leg drives a real browser through a residential proxy, so a slow
            # page load or a navigation racing an evaluate is an operational failure, not a
            # defect. logger.exception buried these under stack traces that read like crashes.
            logger.error(
                f"Browser leg failed for {username}: {type(e).__name__}: "
                f"{str(e).splitlines()[0][:160]}"
            )
            return False
        except Exception as e:
            logger.exception(f"Unexpected error for {username}: {e}")
            return False
        finally:
            ctx = getattr(self, "_pw_context", None)
            if ctx is not None:
                try:
                    await ctx.close()
                except Exception:
                    logger.debug('[silent] await ctx.close() :: Exception')
                self._pw_context = None
                self._pw_page = None
            # The kept-open login browser (REUSE_LOGIN_BROWSER) — usually it IS _pw_context
            # and was just closed above; close it here when the run ended before the
            # Formulario leg took it over. Closing twice is harmless.
            login_ctx = getattr(self, "_login_context", None)
            if login_ctx is not None:
                if login_ctx is not ctx:
                    try:
                        await login_ctx.close()
                    except Exception:
                        logger.debug('[silent] await login_ctx.close() :: Exception')
                self._login_context = None
                self._login_page = None
            self._remove_login_profile()
            if self.session:
                self.session.close()


# =================================================================================
# SETTINGS CACHE — posto_id from the dashboard, refreshed once per claim cycle so a
# dashboard-side change propagates without redeploying this bot.
# =================================================================================
_settings_cache: dict = {}


def refresh_settings_cache():
    global _settings_cache
    s = get_settings()
    if s:
        _settings_cache = s


def get_settings_posto_id():
    return _settings_cache.get("postoId")


# =================================================================================
# LIVE STATUS TABLE — in-memory, updated on every single dashboard report so the
# local process (console / journalctl -f / logs/api_bot.log) always has an
# up-to-the-second view of every in-flight account's current stage, independent of
# and in addition to the dashboard's own BookingWorker view. main()'s loop prints
# this as a compact table every cycle.
# =================================================================================
_live_status: Dict[
    str, dict
] = {}  # account_id -> {username, stage, event, detail, updated_at}


def _update_live_status(
    account_id: Optional[str],
    username: str,
    stage: Optional[str],
    event: str,
    detail: Optional[str] = None,
):
    if not account_id:
        return
    _live_status[account_id] = {
        "username": username,
        "stage": stage or "-",
        "event": event,
        "detail": (detail or "")[:100],
        "updated_at": time.time(),
    }
    # Adicionar à timeline (para o state.json que o backend lê)
    _append_event(event, detail or "", username, stage or "")


def _clear_live_status(account_id: Optional[str]):
    if account_id:
        _live_status.pop(account_id, None)
    _append_event("cleared", "", "", "")


def format_status_table() -> str:
    """A compact, human-scannable snapshot of every currently-tracked account."""
    if not _live_status:
        return "  (no accounts currently in flight)"
    now = time.time()
    rows = sorted(
        _live_status.values(), key=lambda r: str(r.get("username") or "UNKNOWN")
    )
    lines = []
    for r in rows:
        age = now - r["updated_at"]
        username = str(r.get("username") or "UNKNOWN")
        stage = str(r.get("stage") or "-")
        event = str(r.get("event") or "-")
        detail = str(r.get("detail") or "")[:100]
        lines.append(
            f"  {username:<18} | {stage:<11} | {event:<28} | {age:5.1f}s ago | {detail}"
        )
    return "\n".join(lines)


# =================================================================================
# ENTRY POINT — dashboard-polling concurrent processing
# =================================================================================
async def process_single_account(
    account: dict, semaphore: asyncio.Semaphore, worker_id: int
) -> bool:
    """Process one claimed account with retries, one dedicated proxy for the whole run."""
    async with semaphore:
        username = account.get("loginUsername", "?")
        is_scout_account = bool(account.get("is_scout", False))

        user_log_dir = os.path.join(WORKING_DIR, "logs", "users")
        os.makedirs(user_log_dir, exist_ok=True)
        user_handler = logging.FileHandler(
            os.path.join(user_log_dir, f"{username}.log"), mode="a", encoding="utf-8"
        )
        user_handler.setLevel(logging.DEBUG)
        user_handler.setFormatter(
            logging.Formatter(
                "%(asctime)s | %(levelname)-8s | %(funcName)-30s | %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        logger.addHandler(user_handler)

        proxy = get_unassigned_proxy(scout=is_scout_account)
        proxy_display = f"{proxy['ip']}:{proxy['port']}" if proxy else "NONE"
        if not proxy:
            # FIX (Fase 3): modo seguro. Rodar "proxyless" queima o IP de casa/servidor contra
            # um site com DataDome + WAF e arrisca bloqueio permanente. Env
            # REQUIRE_PROXY=1 (default) faz o worker esperar pelo próximo ciclo em vez de
            # correr sem proxy. REQUIRE_PROXY=0 volta ao comportamento antigo.
            if REQUIRE_PROXY:
                logger.warning(
                    f"[Worker-{worker_id}][{username}] Sem proxy disponível — conta devolvida "
                    f"ao pool (REQUIRE_PROXY=1). Tentará de novo no próximo ciclo."
                )
                report_event(
                    account.get("id"),
                    "no_proxy_available",
                    "proxy pool exhausted, account released (REQUIRE_PROXY=1)",
                    "IDLE",
                )
                report_status(account.get("id"), "NOT_LOGGED_IN")
                _update_live_status(
                    account.get("id"),
                    username,
                    "IDLE",
                    "no_proxy_wait",
                    "REQUIRE_PROXY=1",
                )
                _requeue_failed_account(account, 60, "no free proxy")
                _clear_live_status(account.get("id"))
                logger.removeHandler(user_handler)
                user_handler.close()
                return False
            logger.warning(
                f"[Worker-{worker_id}][{username}] No unassigned proxy available — running proxyless"
            )
            report_event(
                account.get("id"),
                "no_proxy_available",
                "proxy pool exhausted, running proxyless",
                "IDLE",
            )
        logger.info(
            f"[Worker-{worker_id}] Starting: {username} | Proxy: {proxy_display}"
        )
        _update_live_status(
            account.get("id"),
            username,
            "IDLE",
            "worker_started",
            f"proxy={proxy_display}",
        )
        report_event(
            account.get("id"),
            "worker_started",
            f"worker={worker_id} proxy={proxy_display}",
            "IDLE",
            proxy_id=proxy.get("id") if proxy else None,
        )

        success = False
        blocked = False
        already_booked = False
        stood_down = False  # scout stopped because a SIBLING scout already found slots
        # FIX (2026-11-26): "they detect no slot, exit and start again after 10s" — a
        # scout's job never really ends (no slots yet is not a failure to give up on
        # after a few tries), so it gets an UNBOUNDED attempt count at a flat
        # SCOUT_RETRY_DELAY_SECONDS between runs instead of MAX_RETRIES_PER_ACCOUNT's
        # short, ramping backoff meant for a real account's genuine failures.
        # (is_scout_account was already computed near the top, for proxy-pool selection.)
        attempt_iter = itertools.count() if is_scout_account else range(MAX_RETRIES_PER_ACCOUNT)
        max_attempts_label = "∞" if is_scout_account else str(MAX_RETRIES_PER_ACCOUNT)
        for attempt in attempt_iter:
            # FIX (2026-11-27): "once any scout account detect signal, all scout account
            # exit right now" — with CONCURRENCY_SCOUT > 1, several scouts retry in
            # parallel; one of them finding slots and calling _signal_slots_found() only
            # stopped ITS OWN loop before. Every scout shares this process/event loop, so
            # _sentinel["found"] is a free, instant, zero-HTTP way for every OTHER scout to
            # notice a sibling already found it and stop scouting too, instead of grinding
            # through its own retries for nothing.
            if is_scout_account and _sentinel["found"]:
                logger.info(
                    f"[Worker-{worker_id}][{username}] Another scout already found + "
                    f"signaled slots — stopping this scout too (mission accomplished)"
                )
                stood_down = True
                break
            # One dedicated proxy per run — unless it died. Retrying an account down a proxy
            # that just failed at the transport layer spends the whole retry budget proving
            # the same thing three times.
            # FIX (análise 2026-10-26): o check abaixo só se aplica a proxies da POOL DE
            # ARQUIVO (id "file:..."), que têm registro no _FILE_BENCH local. Proxies do
            # DASHBOARD nunca têm registro — _FILE_BENCH.get(id, 0.0) devolvia 0.0,
            # time()-0.0 > 600 era sempre FALSO na intenção, mas ao contrário do que se
            # via, a comparação <= fazia a troca NUNCA acontecer (correto por acaso).
            # O bug real: quando uma proxy do DASHBOARD falhava no transporte, o
            # handle_proxy_exception reportava ao dashboard, mas o worker jamais a
            # trocava — a condição só cobre a pool local. Agora: se a proxy atual é do
            # dashboard E a tentativa anterior falhou por transporte/proxy, trocar
            # também; se é da pool de arquivo, mantém o check do bench como antes.
            _proxy_is_file = bool(
                proxy and str(proxy.get("id", "")).startswith("") # FIX: permite qualquer proxy
            )
            _proxy_benched = (
                proxy
                and _proxy_is_file
                and time.time() - _FILE_BENCH.get(proxy.get("id"), 0.0)
                <= PROXY_BENCH_SECONDS
            )
            # NOVO (Dia D): Se a tentativa anterior falhou e não foi por "já agendado", 
            # forçar troca de proxy imediatamente para evitar queimar retries num IP envenenado.
            _force_proxy_swap = (
                attempt > 0 
                and not success 
                and not already_booked 
                and not blocked
            )
            _proxy_reported_bad = (
                proxy is not None
                and not _proxy_is_file
                and attempt > 0
                and not success
                and not already_booked
            )
            if proxy and proxy_is_benched(proxy):
                # FIX (2026-12-03): this exit IP is resting (site blocked it). Retrying on it
                # only burns the attempt (and a captcha); wait for a rested proxy instead —
                # the wait does not use up an attempt.
                replacement = get_unassigned_proxy(scout=is_scout_account)
                waited = 0.0
                while replacement is None and waited < PROXY_WAIT_MAX_SECONDS:
                    if waited == 0.0:
                        logger.warning(
                            f"[Worker-{worker_id}][{username}] All proxies are resting "
                            f"(blocked by the site) — waiting for one to come back "
                            f"(up to {PROXY_WAIT_MAX_SECONDS / 60:.0f} min) instead of "
                            f"retrying on a blocked IP"
                        )
                        _update_live_status(account.get("id"), username, "IDLE",
                                            "proxy_rest_wait", "all proxies resting")
                    await asyncio.sleep(20)
                    waited += 20
                    replacement = get_unassigned_proxy(scout=is_scout_account)
                if replacement is None:
                    logger.error(
                        f"[Worker-{worker_id}][{username}] No rested proxy after "
                        f"{waited / 60:.0f} min — ending this run (account goes back to the pool)"
                    )
                    break
            if proxy and (_proxy_benched or _proxy_reported_bad or _force_proxy_swap):
                replacement = get_unassigned_proxy(scout=is_scout_account)
                if replacement and replacement.get("id") != proxy.get("id"):
                    logger.info(
                        f"[Worker-{worker_id}][{username}] Proxy {proxy_display} "
                        f"{'benched' if _proxy_benched else 'falhou/envenenada'} — "
                        f"FORÇANDO troca para {replacement['ip']}:{replacement['port']}"
                    )
                    proxy = replacement
                    proxy_display = f"{proxy['ip']}:{proxy['port']}"
            logger.info(
                f"[Worker-{worker_id}][{username}] Attempt {attempt + 1}/{max_attempts_label} | Proxy: {proxy_display}"
            )
            report_event(
                account.get("id"),
                "attempt_start",
                f"{attempt + 1}/{max_attempts_label}",
                "LOGGING_IN",
                proxy_id=proxy.get("id") if proxy else None,
            )
            # Site marked down (see the SITE-DOWN GATE): don't launch a browser and solve a
            # captcha into an outage — wait for the probe to see it back first.
            if WAIT_FOR_SITE_UP and site_is_down():
                await wait_for_site_up(f"[Worker-{worker_id}][{username}]")
            try:
                bot = VisaAPIBot(account, proxy)
                result = await bot.run()
                if result:
                    success = True
                    break
                is_last_bounded_attempt = (
                    not is_scout_account and attempt >= MAX_RETRIES_PER_ACCOUNT - 1
                )
                if not is_last_bounded_attempt and proxy_is_benched(proxy):
                    # FIX (2026-12-03): this attempt got its exit IP blocked (now resting).
                    # Nothing to wait out — the next attempt swaps to a rested proxy at once.
                    logger.info(
                        f"[Worker-{worker_id}][{username}] Proxy {proxy_display} blocked — "
                        f"retrying NOW on a different proxy (no pause)"
                    )
                elif not is_last_bounded_attempt:
                    wait = (
                        SCOUT_RETRY_DELAY_SECONDS
                        if is_scout_account
                        else random.uniform(3, 8) * (attempt + 1)
                    )
                    logger.info(
                        f"[Worker-{worker_id}][{username}] "
                        f"{'No slots — restarting fresh in' if is_scout_account else 'Retrying in'} "
                        f"{wait:.1f}s..."
                    )
                    _update_live_status(
                        account.get("id"),
                        username,
                        "IDLE",
                        "attempt_retry_wait",
                        f"{wait:.1f}s",
                    )
                    await asyncio.sleep(wait)
            except AlreadyBookedError:
                # The identity already has what this bot exists to obtain. Take it out of the
                # pool rather than letting it be claimed again every cycle.
                logger.warning(
                    f"[Worker-{worker_id}][{username}] This identity already holds an "
                    f"appointment — retiring it from the pool, no retries"
                )
                report_status(account.get("id"), "COMPLETED")
                report_event(
                    account.get("id"),
                    "already_has_appointment",
                    "server refused a new application: existing one has a future appointment",
                    "COMPLETED",
                )
                already_booked = True
                break
            except CaptchaBlockedError as e:
                logger.error(
                    f"[Worker-{worker_id}][{username}] CAPTCHA BLOCKED — stopping retries: {e}"
                )
                blocked = True
                break
            except Exception as e:
                logger.error(f"[Worker-{worker_id}][{username}] Error: {e}")
                if note_proxy_blocked(proxy, e) or proxy_is_benched(proxy):
                    # FIX (2026-12-03): blocked exit IP — switch to a rested proxy right away.
                    logger.info(
                        f"[Worker-{worker_id}][{username}] Proxy {proxy_display} blocked — "
                        f"retrying NOW on a different proxy (no pause)"
                    )
                elif is_scout_account:
                    await asyncio.sleep(SCOUT_RETRY_DELAY_SECONDS)
                elif attempt < MAX_RETRIES_PER_ACCOUNT - 1:
                    await asyncio.sleep(5)

        if success and is_scout_account:
            # A scout's "success" is finding + signaling slots — it never books. Do NOT mark
            # it 'sucesso' in the CSV (that would retire it from every future run).
            logger.info(
                f"[Worker-{worker_id}] {username} — scout found slots and signaled "
                f"(not booked; stays available for the next run)"
            )
        elif success:
            logger.info(f"[Worker-{worker_id}] {username} — APPOINTMENT BOOKED!")
            # FIX (2026-10-28): marcar a conta como 'sucesso' no creds_2.csv
            # para não ser reusada em runs seguintes. O site recusa nova
            # aplicação para contas com agendamento futuro — reusar a conta
            # seria desperdiçar captcha + tempo de login que vão falhar.
            _mark_account_as_booked(username)
        elif already_booked:
            logger.info(
                f"[Worker-{worker_id}] {username} — already had an appointment, retired"
            )
            # FIX (2026-10-28): o site disse que a conta já tem agendamento futuro
            # (AlreadyBookedError). Marcar como 'sucesso' no CSV — comportamento
            # igual ao booking explícito, para não voltar a tentar esta conta.
            _mark_account_as_booked(username)
        elif blocked:
            # Release the claim here too. Without this the account keeps claimedAt set
            # forever — /api/account/claim hard-requires claimedAt IS NULL, so a
            # reCAPTCHA-blocked account was permanently removed from the pool by a condition
            # that is transient. The event below still stamps lastEventAt, so the claim
            # route's 15-minute double-claim guard gives it a natural cooldown.
            report_status(account.get("id"), "NOT_LOGGED_IN")
            report_event(
                account.get("id"),
                "login_captcha_blocked",
                "recaptcha block limit reached",
                "FAILED",
            )
            logger.info(
                f"[Worker-{worker_id}] {username} — blocked (reCAPTCHA limit), claim released"
            )
            _requeue_failed_account(
                account, FAILED_ACCOUNT_BLOCKED_DELAY_SECONDS, "reCAPTCHA blocked"
            )
        elif stood_down:
            # FIX (2026-11-27): a sibling scout already found + signaled slots — this is
            # NOT a failure (worker_exhausted would misreport it as one), it's a deliberate
            # stand-down. Release the claim normally so this scout account is available
            # again for a future scouting round.
            report_status(account.get("id"), "NOT_LOGGED_IN")
            report_event(
                account.get("id"),
                "scout_stood_down",
                "another scout already found + signaled slots — stood down, not booking",
                "COMPLETED",
            )
            logger.info(
                f"[Worker-{worker_id}] {username} — stood down (sibling scout already found slots)"
            )
        else:
            # Release the claim so it can be retried later (by this bot or the other path).
            report_status(account.get("id"), "NOT_LOGGED_IN")
            report_event(
                account.get("id"),
                "worker_exhausted",
                f"{MAX_RETRIES_PER_ACCOUNT} attempts, all failed",
                "STOPPED",
            )
            logger.info(
                f"[Worker-{worker_id}] {username} — failed all {MAX_RETRIES_PER_ACCOUNT} attempts"
            )
            _requeue_failed_account(
                account,
                FAILED_ACCOUNT_RETRY_DELAY_SECONDS,
                f"failed all {MAX_RETRIES_PER_ACCOUNT} attempts",
            )

        _clear_live_status(account.get("id"))
        logger.removeHandler(user_handler)
        user_handler.close()
        return success


# FIX (análise 2026-10-26): contas cujo login híbrido já falhou (WAF recusou o navegador
# daquela saída). Nas tentativas seguintes destas contas o login vai DIRETO ao HTTP puro —
# cada retry híbrido inútil custava ~90s + 1 captcha. Limpa quando o híbrido volta a logar.
_hybrid_failed_accounts: set = set()
HTTP_LOGIN_AFTER_HYBRID_FAIL = os.environ.get(
    "HTTP_LOGIN_AFTER_HYBRID_FAIL", "1"
).lower() not in ("0", "false", "no", "")


async def _boot_health_check(local_mode: bool) -> None:
    """QoL enterprise: estado das dependências no boot, antes da 1ª conta.

    Verifica (rápido, sem gastar captcha):
      1. Dashboard API (máquina)     — claim/settings funcionam?
      2. CapSolver                   — saldo em USD (a unidade de custo real)
      3. Donut Browser (se ativado)  — API alcançável + plano lança browser (/run)?
      4. Site alvo                   — GET na página de login responde?
      5. Pool de proxies (arquivo)   — quantas vivas de uma amostra de 3
    Cada linha traz [OK]/[ATENÇÃO]/[OFF]. Nada derruba o bot — é informação
    para o operador decidir.
    """
    import httpx as _httpx

    print()
    logger.info("=" * 60)
    logger.info("  HEALTH CHECK — dependências do bot")
    logger.info("=" * 60)

    # 1. Dashboard
    if local_mode:
        logger.info("  1. Dashboard: OFF (modo local, CREDS_FILE em uso)")
    else:
        try:
            st, data = _dash_request("GET", "/api/settings", timeout=10)
            if st == 200:
                enabled = data.get("enabled")
                logger.info(
                    f"  1. Dashboard: OK (enabled={enabled}, "
                    f"posto={data.get('postoId')})"
                )
            else:
                logger.warning(f"  1. Dashboard: ATENÇÃO — /api/settings HTTP {st}")
        except Exception as e:
            logger.warning(f"  1. Dashboard: ATENÇÃO — {type(e).__name__}")

    # 2. CapSolver saldo
    if CAPSOLVER_API_KEY:
        try:
            r = await asyncio.to_thread(
                _httpx.post,
                "https://api.capsolver.com/getBalance",
                json={"clientKey": CAPSOLVER_API_KEY},
                timeout=15,
            )
            d = r.json()
            if d.get("errorId", 1) == 0:
                bal = d.get("balance", 0)
                nivel = "OK" if bal > 5 else "ATENÇÃO (saldo baixo)"
                logger.info(f"  2. CapSolver: {nivel} — saldo ${bal:.2f}")
            else:
                logger.warning(
                    f"  2. CapSolver: ATENÇÃO — {d.get('errorDescription', 'erro')}"
                )
        except Exception as e:
            logger.warning(f"  2. CapSolver: ATENÇÃO — {type(e).__name__}")
    else:
        logger.warning("  2. CapSolver: OFF (sem chave)")

    # 3. Antidetect Browser (BitBrowser preferido, Donut fallback)
    if BITBROWSER_ENABLED:
        try:
            bb = BitBrowserClient(BITBROWSER_API_URL)
            if bb.ping():
                logger.info(f"  3. BitBrowser: OK — API no ar ({BITBROWSER_API_URL})")
            else:
                logger.info("  3. BitBrowser: ATENÇÃO — API não respondeu")
        except Exception:
            logger.info("  3. BitBrowser: ATENÇÃO — inalcançável")
    elif DONUT_ENABLED:
        try:
            d = get_donut_or_none()
            if d is None:
                if time.time() < _donut_run_blocked_until:
                    logger.info("  3. Donut: OK (API no ar) — /run pago (402), usando Chromium")
                else:
                    logger.info("  3. Donut: ATENÇÃO — API não respondeu")
            else:
                logger.info("  3. Donut: OK — API no ar")
        except Exception:
            logger.info("  3. Donut: ATENÇÃO — inalcançável, usará Chromium local")
    else:
        logger.info("  3. Antidetect: OFF (nem BitBrowser nem Donut configurados)")

    # 4. Site alvo (GET na home, sem proxy — só saber se está no ar)
    try:
        r = await asyncio.to_thread(_httpx.get, f"{BASE_URL}/VistosOnline/", timeout=15)
        logger.info(f"  4. Site alvo: OK — HTTP {r.status_code}")
    except Exception as e:
        logger.warning(f"  4. Site alvo: ATENÇÃO — {type(e).__name__}")

    # 5. Pool de proxies de arquivo (amostra de 3, sem gastar nada)
    if PROXY_LIST_FILE:
        try:
            from curl_cffi import requests as _curl

            sample = _load_proxy_file(PROXY_LIST_FILE)[:3]
            vivas = 0
            for p in sample:
                try:
                    purl = (
                        f"http://{p.get('username')}:{p.get('password')}"
                        f"@{p['ip']}:{p['port']}"
                    )
                    rr = await asyncio.to_thread(
                        _curl.get,
                        f"{BASE_URL}/VistosOnline/",
                        impersonate="chrome",
                        proxy=purl,
                        timeout=12,
                    )
                    if rr.status_code == 200:
                        vivas += 1
                except Exception:
                    logger.debug('[silent] vivas += 1 :: Exception')
            logger.info(
                f"  5. Pool arquivo: {vivas}/3 vivas na amostra "
                f"({'OK' if vivas else 'ATENÇÃO — nenhuma viva'})"
            )
        except Exception as e:
            logger.warning(f"  5. Pool arquivo: ATENÇÃO — {type(e).__name__}")
    else:
        logger.info("  5. Pool: via dashboard (/api/proxy/unassigned)")

    logger.info("=" * 60)
    print()


async def main():
    LOCAL_MODE = bool(CREDS_FILE and _local_accounts)
    if not MACHINE_TOKEN and not LOCAL_MODE:
        logger.error(
            "MACHINE_TOKEN is required (= the dashboard's SOCKET_INTERNAL_SECRET). Exiting."
        )
        sys.exit(1)
    # FIX (Fase 1): validação de NEXT_API_BASE no boot. Antes, um valor vazio só aparecia como
    # "UnsupportedProtocol: Request URL is missing an 'http://' or 'https://' protocol" no meio
    # de um run de sucesso (log 2026-10-26 16:29) — barato de checar aqui, caro de descobrir
    # pelo log quando o cliente perde o feed inteiro do dashboard.
    if not NEXT_API_BASE.startswith(("http://", "https://")):
        logger.error(
            f"NEXT_API_BASE inválido: '{NEXT_API_BASE}' — precisa começar com http:// ou "
            f"https://. Verifique o .env. Exiting."
        )
        sys.exit(1)
    if LOCAL_MODE:
        logger.info(
            "\\n"
            + "=" * 60
            + "\\n  LOCAL MODE — Donut will be used if configured\\n"
            + "=" * 60
            + "\\n"
        )

    # FIX (Fase 4): dashboard embutido (Flask + WebSocket). O .env tem DASHBOARD_ENABLED/
    # DASHBOARD_PORT/DASHBOARD_TOKEN — mas o bot nunca os lia, e o dashboard_server.py
    # (leitor de logs) usava a MESMA porta 8080, então os dois não podiam correr juntos.
    # Agora o embutido arranca aqui quando DASHBOARD_ENABLED=1; o dashboard_server.py
    # passa a usar DASHBOARD_PORT_LOGS (default 8081).
    if os.environ.get("DASHBOARD_ENABLED", "1").lower() not in ("0", "false", "no", ""):
        try:
            import dashboard as _dashboard

            # O dashboard espera um dict de sentinela com as chaves 'sentinel_id'/
            # 'generation'/'found'/'slot_data'/'event' (acessadas via .get, defensivo).
            # Este build não elege sentinela, então um dict vazio mantém a API contente.
            _dashboard.set_state_refs(_live_status, _sentinel, format_status_table)
            _dashboard.set_event_loop(asyncio.get_running_loop())
            # FIX (2026-10-29): anexar log handler para alimentar o terminal de
            # logs ao vivo no dashboard (painel inferior com scroll em tempo real)
            try:
                _dashboard.attach_log_handler(logger)
            except Exception as _e:
                logger.debug(f"[Dashboard] attach_log_handler falhou (non-fatal): {_e}")
            _dashboard.start_in_thread(
                token=os.environ.get("DASHBOARD_TOKEN", "") or None,
                host=os.environ.get("DASHBOARD_HOST", "0.0.0.0"),
                port=int(os.environ.get("DASHBOARD_PORT", "8080")),
            )
        except Exception as exc:
            logger.warning(
                f"[Dashboard] Embutido não arrancou (non-fatal): "
                f"{type(exc).__name__}: {exc}"
            )

    # CENTRAL (2026-12-03): report devices/accounts/bookings/events to the signal server.
    try:
        _central_task = asyncio.get_running_loop().create_task(_central_reporter_loop())
        _bg_tasks.add(_central_task)
        _central_task.add_done_callback(_bg_tasks.discard)
    except Exception as exc:
        logger.warning(f"[Central] reporter not started (non-fatal): {exc}")

    logger.info(
        f"\n{'=' * 60}\n  VISA API BOT v3 — DASHBOARD-INTEGRATED MODE\n"
        f"  Dashboard: {NEXT_API_BASE}\n  Concurrency: {CONCURRENCY}\n"
        f"  Nationality: {NATIONALITY} | Residence: {COUNTRY_OF_RESIDENCE}"
        f"{' | Address: ' + RESIDENCE_ADDRESS if RESIDENCE_ADDRESS else ''}\n"
        f"  Posto: {POSTO_ID_OVERRIDE + ' (LOCAL OVERRIDE — dashboard ignored)' if POSTO_ID_OVERRIDE else 'from dashboard'}\n"
        f"  Slot watch: {'on, ~%.0fs' % SLOT_POLL_INTERVAL if SLOT_WATCH else 'off'}\n{'=' * 60}\n"
    )

    # DIA D: NTP sync no arranque (P3)
    if dia_d_kit and dia_d_kit.NTP_SYNC_ON_BOOT:
        try:
            dia_d_kit.sync_ntp()
        except Exception as _e:
            logger.warning(f"[DiaD] NTP sync falhou (non-fatal): {_e}")

    # DIA D: iniciar captcha pool refiller (P2)
    if dia_d_kit and dia_d_kit.CAPTCHA_POOL_SIZE > 0:
        try:
            async def _mint_captcha():
                try:
                    token = await solve_captcha(
                        CAPSOLVER_API_KEY, "capsolver",
                        action="SCHEDULE_EVISA",
                        website_url=f"{BASE_URL}/VistosOnline/Schedule.jsp",
                    )
                    return token
                except Exception as e:
                    logger.debug(f"[CaptchaPool] mint erro: {e}")
                    return None
            dia_d_kit.set_captcha_solver_fn(_mint_captcha)
            await dia_d_kit.start_captcha_pool_refiller(_mint_captcha)
        except Exception as _e:
            logger.warning(f"[DiaD] Captcha pool não arrancou (non-fatal): {_e}")

    # QoL enterprise (2026-10-27): HEALTH CHECK no boot — um resumo de 5 linhas com o
    # estado de cada dependência ANTES de processar a primeira conta. Se algo estiver
    # vermelho, o operador vê no primeiro segundo em vez de descobrir no 1º run.
    await _boot_health_check(LOCAL_MODE)
    # INICIALIZAR WARM POOL (aqui é o local correto!)
    #warm_pool_task = asyncio.create_task(manage_warm_pool(target_size=3))
    #logger.info("[Main] Warm Pool Manager iniciado em background.")

    _rejected_ids: set = set()  # accounts ONLY_USERNAMES has already turned away
    semaphore = asyncio.Semaphore(CONCURRENCY)
    in_flight: List[asyncio.Task] = []
    cycle = 0
    claimed_none_streak = 0

    while True:
        cycle += 1
        # --- BACKEND COMMUNICATION (v4 fusion — portado do Code B) ---
        # Ler comandos do backend (pause, resume, force_signal, force_reelection)
        # Escrever estado para o backend (state.json)
        _read_control_json()
        _write_state_json()

        # Bot pause check — se o bot foi pausado via dashboard, não claim novas contas
        # (as contas em curso continuam a correr até terminarem).
        if _bot_paused:
            logger.info(f"[Cycle {cycle}] BOT PAUSED via dashboard — não vai claim novas contas "
                        f"(em curso continuam)")
            in_flight = [t for t in in_flight if not t.done()]
            if in_flight:
                logger.info(f"[Cycle {cycle}] {len(in_flight)} account(s) still in flight:\n"
                            f"{format_status_table()}")
            await asyncio.sleep(POLL_INTERVAL * 2)
            continue

        if not LOCAL_MODE:
            refresh_settings_cache()
            settings = _settings_cache
            if not settings or not settings.get("enabled"):
                logger.info(
                    f"[Cycle {cycle}] Dashboard automation disabled or unreachable — idling"
                )
                await asyncio.sleep(POLL_INTERVAL * 4)
                continue
        else:
            settings = {"enabled": True}

        # Drop finished tasks from the in-flight list.
        in_flight = [t for t in in_flight if not t.done()]

        # Provider-level halt: the proxy PLAN is out of quota/credit, so every account we
        # claim would burn its retry budget on 402/422 and be released 15 minutes cold for
        # nothing. Stop claiming until a human tops the plan up.
        halt_left = provider_halt_remaining()
        if halt_left > 0:
            if not in_flight:
                logger.warning(
                    f"[Cycle {cycle}] Provider halt active — {halt_left / 60:.1f} min left. "
                    f"Not claiming accounts (proxy plan out of quota)."
                )
                await asyncio.sleep(min(POLL_INTERVAL * 4, halt_left))
                continue

        # Circuit breaker (2026-10-27): o site recusando o login GLOBALMENTE
        # (bd-blocks em várias saídas diferentes — janela noturna/manutenção do WAF).
        # Mesma lógica do provider-halt: pausar claims em vez de queimar 1 captcha
        # por conta numa janela em que nada vai logar.
        bd_left = bd_halt_remaining()
        if bd_left > 0:
            if not in_flight:
                logger.warning(
                    f"[Cycle {cycle}] Site halt (circuit breaker) — {bd_left / 60:.1f} min "
                    f"left. Não claimando contas: o site recusou o login de várias saídas "
                    f"diferentes seguidas (bloqueio global, tipicamente noturno)."
                )
                await asyncio.sleep(min(POLL_INTERVAL * 4, bd_left))
                continue

        # PAUSE via dashboard (2026-11-05): o botão Pause do dashboard embutido
        # (dashboard.py — threading.Event thread-safe, lido aqui via is_paused())
        # agora é honrado. Pausado = não claimar contas novas; as contas em curso
        # continuam até terminar (mesma semântica do provider-halt acima).
        try:
            import dashboard as _dash_pause
            if _dash_pause.is_paused():
                if in_flight:
                    logger.info(
                        f"[Cycle {cycle}] PAUSED via dashboard — {len(in_flight)} conta(s) "
                        f"em curso continuam; nenhuma conta nova será claimada"
                    )
                else:
                    logger.info(
                        f"[Cycle {cycle}] PAUSED via dashboard — aguardando resume..."
                    )
                await asyncio.sleep(min(POLL_INTERVAL, 15))
                continue
        except Exception:
            pass

        # Top up to CONCURRENCY by claiming fresh accounts.
        claimed_this_cycle = 0
        # ONLY_USERNAMES pins a run to named accounts. The pool mixes adults with 11 identities
        # registered on the site as children — profile.jsp reports bdays from 2015 to 2023 — and
        # the reference implementation rejects an application outright on "inferior a 15 anos".
        # A result from a randomly claimed account cannot distinguish "our changes did not work"
        # from "this applicant is nine years old".
        # The skip budget is what keeps this a filter rather than a spin: claim_account() hands
        # back whatever the pool offers, so without a bound a cycle in which no wanted account is
        # ever offered loops forever, re-claiming and releasing as fast as the dashboard answers.
        # A skip still costs a claim and a release, so the budget has to be small: at 40 per
        # ~20s cycle this filter generated ~120 dashboard round-trips a minute purely to look for
        # a name. Keep it to a handful, and remember across cycles which ids were already
        # rejected so the same unwanted accounts are not re-claimed forever.
        skips_left = 5 if ONLY_USERNAMES else 0
        # FIX (2026-10-28): Scout pattern — lançar workers scouts PRIMEIRO se
        # CONCURRENCY_SCOUT > 0 e houver contas scout no CSV. Os scouts tornam-se
        # SENTINEL imediatamente (poll /slots, signal aos followers) enquanto os
        # reais ficam em keepalive-only. Isto protege os IPs das contas reais —
        # se o WAF bloquear o scout, os reais continuam intactos.
        scouts_in_flight = sum(
            1 for t in in_flight
            if not t.done() and getattr(t, "_is_scout", False)
        )
        scouts_to_launch = CONCURRENCY_SCOUT - scouts_in_flight if CONCURRENCY_SCOUT > 0 else 0
        # Primeiro: lançar scouts (até CONCURRENCY_SCOUT)
        while scouts_to_launch > 0 and len(in_flight) < CONCURRENCY:
            account = claim_account(scout_only=True)
            if not account:
                # Não há mais scouts disponíveis — parar de tentar
                break
            claimed_this_cycle += 1
            worker_id = len(in_flight) + 1
            task = asyncio.create_task(
                process_single_account(account, semaphore, worker_id)
            )
            task._is_scout = True  # type: ignore[attr-defined]
            in_flight.append(task)
            logger.info(f"[Cycle {cycle}] Launched SCOUT worker {worker_id}: "
                        f"{account.get('loginUsername', '?')}")
            scouts_to_launch -= 1
            await asyncio.sleep(random.uniform(LOGIN_STAGGER_MIN, LOGIN_STAGGER_MAX))
        # Depois: lançar reais (resto do CONCURRENCY)
        while len(in_flight) < CONCURRENCY:
            account = claim_account()
            if not account:
                break
            if (
                ONLY_USERNAMES
                and account.get("loginUsername", "") not in ONLY_USERNAMES
            ):
                report_status(account.get("id"), "NOT_LOGGED_IN")
                _rejected_ids.add(account.get("id"))
                skips_left -= 1
                if skips_left <= 0:
                    logger.info(
                        f"[Cycle {cycle}] None of ONLY_USERNAMES offered in 5 claims "
                        f"({len(_rejected_ids)} skipped so far) — waiting for the next cycle"
                    )
                    break
                await asyncio.sleep(0.5)
                continue
            claimed_this_cycle += 1
            worker_id = len(in_flight) + 1
            task = asyncio.create_task(
                process_single_account(account, semaphore, worker_id)
            )
            in_flight.append(task)
            # FIX (Fase: anti rate-limit): stagger REAL entre logins. Antes 0.5-1.5s,
            # o que lançava 3 workers quase juntos — e o WAF respondeu com 403
            # intermitentes nos testes (2026-10-26). LOGIN_STAGGER_MIN/MAX (default
            # 3-8s) espalha os logins: 3 workers => ~3-24s entre o início de cada um.
            await asyncio.sleep(random.uniform(LOGIN_STAGGER_MIN, LOGIN_STAGGER_MAX))

        if claimed_this_cycle:
            claimed_none_streak = 0
            logger.info(
                f"[Cycle {cycle}] Claimed {claimed_this_cycle} fresh account(s)"
            )
        elif not in_flight:
            # Nothing running AND nothing to claim — genuinely idle. Report this clearly but
            # not on every single poll (that would spam the log at POLL_INTERVAL cadence).
            claimed_none_streak += 1
            if claimed_none_streak == 1 or claimed_none_streak % 12 == 0:
                logger.info(
                    f"[Cycle {cycle}] No unclaimed accounts available — idling "
                    f"(checked {claimed_none_streak}x since last activity)"
                )

        # Realtime status snapshot — every in-flight account's current stage, updated by
        # every single _report() call (see VisaAPIBot._report / format_status_table).
        if in_flight:
            logger.info(
                f"[Cycle {cycle}] {len(in_flight)} account(s) in flight:\n{format_status_table()}"
            )
        # FIX (Fase 3): métricas por etapa no snapshot — sucesso/falha acumulado por step
        # (login/formulário/vagas/booking). É o jeito rápido de ver ONDE os runs morrem.
        if cycle % 12 == 0 or (in_flight and cycle % 6 == 0):
            logger.info(f"[Metrics] {log_metrics_summary()}")
            # QoL enterprise: contagem de captchas resolvidos desde o boot — a unidade
            # de custo real da operação. (CapSolver ~$1-2/1000 = ~$0.002-0.003 cada)
            _captchas_solved = _step_metrics.get("login", {}).get("start", 0)  # aprox.
            n_solved = _captcha_count[0]
            logger.info(
                f"[Cost] captchas resolvidos desde o boot: {n_solved} "
                f"(~${n_solved * 0.0025:.2f}) | agendamentos concluídos: "
                f"{_step_metrics.get('booking', {}).get('ok', 0)}"
            )

        await asyncio.sleep(POLL_INTERVAL)

# ==============================================================================
# WARM POOL & FINGERPRINT GENERATION (Dia D Boost)
# Tecnologia de ponta: Fingerprinting determinístico (mesma conta = mesmo fingerprint)
# para evitar que o WAF detecte "múltiplas identidades" no mesmo IP de forma suspeita.
# ==============================================================================
_WARM_SESSIONS_POOL: List[Dict[str, Any]] = []
_WARM_POOL_LOCK = asyncio.Lock()

def generate_cutting_edge_fingerprint(seed: Optional[str] = None) -> Dict[str, Any]:
    """
    Gera um fingerprint realista e único. 
    Se 'seed' (ex: username) for fornecido, o fingerprint é determinístico.
    Isto é CRUCIAL: se a sessão cair e for recriada, o WAF vê o mesmo browser, 
    evitando flags de "comportamento anómalo".
    """
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    ]
    
    if seed:
        import hashlib
        hash_val = int(hashlib.md5(seed.encode()).hexdigest(), 16)
        ua_idx = hash_val % len(user_agents)
        locale_idx = hash_val % 3
        tz_idx = hash_val % 3
        vp_idx = hash_val % 4
    else:
        ua_idx = random.randint(0, len(user_agents) - 1)
        locale_idx = random.randint(0, 2)
        tz_idx = random.randint(0, 2)
        vp_idx = random.randint(0, 3)

    locales = ['pt-PT', 'pt-BR', 'en-US']
    timezones = ['Europe/Lisbon', 'Europe/Paris', 'Europe/London']
    viewports = [
        {'width': 1920, 'height': 1080},
        {'width': 1366, 'height': 768},
        {'width': 1536, 'height': 864},
        {'width': 1440, 'height': 900},
    ]

    return {
        'user_agent': user_agents[ua_idx],
        'viewport': viewports[vp_idx],
        'locale': locales[locale_idx],
        'timezone': timezones[tz_idx],
        'screen': {'width': viewports[vp_idx]['width'], 'height': viewports[vp_idx]['height']},
    }

async def create_warm_session_with_rotation(account: dict, proxy: Optional[dict]) -> Optional[Dict[str, Any]]:
    """
    Cria uma sessão pré-aquecida (Login + Questionário + Formulário) pronta para disparar.
    Reutiliza a tua infraestrutura existente (_get_shared_browser, stealth_async) para 
    garantir 100% de compatibilidade sem duplicar lógica complexa.
    """
    context = None
    try:
        # 1. Gerar fingerprint (determinístico pelo username para consistência)
        fp = generate_cutting_edge_fingerprint(seed=account.get("loginUsername"))
        
        # 2. Obter o browser partilhado (já configurado com as tuas flags BROWSER_MILITAR)
        browser = await _get_shared_browser()
        
        # 3. Configurar proxy para o contexto
        proxy_cfg = None
        if proxy and proxy.get("ip") and proxy.get("port"):
            proxy_cfg = {"server": f"http://{proxy['ip']}:{proxy['port']}"}
            if proxy.get("username"):
                proxy_cfg["username"] = proxy["username"]
                proxy_cfg["password"] = proxy.get("password") or ""

        # 4. Criar contexto com fingerprint personalizado
        context = await browser.new_context(
            user_agent=fp['user_agent'],
            viewport=fp['viewport'],
            locale=fp['locale'],
            timezone_id=fp['timezone'],
            proxy=proxy_cfg,
            device_scale_factor=1.0,
            has_touch=False,
            is_mobile=False,
        )
        
        # 5. Aplicar stealth (usa a tua função já importada no topo do ficheiro)
        if stealth_async:
            await stealth_async(context)
        
        # 6. Instanciar temporariamente o bot para reutilizar a TUA lógica de preenchimento robusta
        # Isto é genial: não duplicamos 500 linhas de código HAMMER/Recovery, usamos o que já funciona.
        temp_bot = VisaAPIBot(account, proxy)
        page = await context.new_page()
        temp_bot._pw_context = context
        temp_bot._pw_page = page
        
        # Sincronizar cookies iniciais (se houver)
        temp_bot.session = temp_bot._create_session()
        
        # 7. Executar o TEU fluxo de aquecimento comprovado
        logger.info(f"[WarmPool] A aquecer sessão para {account.get('loginUsername')}...")
        form_success = await temp_bot.step_fill_formulario()
        
        if not form_success:
            logger.warning(f"[WarmPool] Falha no aquecimento de {account.get('loginUsername')} (formulário falhou)")
            await context.close()
            return None
            
        # Se chegou aqui, a página está no Schedule.jsp, cookies sincronizados, sessão QUENTE!
        logger.info(f"[WarmPool] ✅ Sessão quente pronta para {account.get('loginUsername')}")
        return {
            'page': page,
            'context': context,
            'bot_instance': temp_bot, # Guardamos a instância para reutilizar a sessão httpx e métodos
            'fingerprint': fp,
            'created_at': time.time(),
            'account_id': account.get("id")
        }
        
    except Exception as e:
        logger.error(f"[WarmPool] Erro crítico ao criar sessão quente: {type(e).__name__}: {e}")
        return None
    finally:
        # Segurança: se falhar a meio e 'context' existir mas não foi retornado, fechar para não vazar memória
        if context is not None and 'page' not in locals():
            try:
                await context.close()
            except Exception:
                pass

async def manage_warm_pool(target_size: int = 3):
    """
    Background task que mantém a pool de sessões quentes abastecida.
    Chamar isto no main() antes do loop principal, numa task separada.
    """
    while True:
        try:
            async with _WARM_POOL_LOCK:
                # Limpar sessões expiradas (ex: mais de 15 min, o token CSRF pode morrer)
                now = time.time()
                _WARM_SESSIONS_POOL[:] = [s for s in _WARM_SESSIONS_POOL if now - s['created_at'] < 900]
                
                current_size = len(_WARM_SESSIONS_POOL)
                needed = target_size - current_size
                
                if needed > 0:
                    logger.info(f"[WarmPool] Pool a {current_size}/{target_size}. A mintar {needed} novas sessões...")
                    # Aqui irias buscar contas/proxies disponíveis do teu pool principal
                    # Para este exemplo, é um placeholder de como integrar no teu main loop
                    # account = claim_account()
                    # proxy = get_unassigned_proxy()
                    # if account and proxy:
                    #     session = await create_warm_session_with_rotation(account, proxy)
                    #     if session:
                    #         _WARM_SESSIONS_POOL.append(session)
            
            await asyncio.sleep(30) # Verificar a cada 30s
        except asyncio.CancelledError:
            logger.info("[WarmPool] Gestor de pool cancelado.")
            break
        except Exception as e:
            logger.error(f"[WarmPool] Erro no loop da pool: {e}")
            await asyncio.sleep(10)

# ==============================================================================
# FIM DO WARM POOL MODULE
# ==============================================================================
if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Interrupted; exiting")
