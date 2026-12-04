"""Painel local e coletor de CSVs do Backoffice CIEE e Airtable."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
import csv
import json
import os
import re
import webbrowser

from firebase_sync import SETTINGS, aggregate, authorize, configuration, queue_event, sync_pending

BACKOFFICE = "https://web.ciee.org.br/login/backoffice"
SCHEDULE_FILE_NAME = "agenda.json"
APP = Path(__file__).with_name("index.html")
PROFILE = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "CIEE-Conferencia" / "Edge"
HOST = "127.0.0.1"
PORT = 8765
ORIGIN = f"http://localhost:{PORT}"
pool = ThreadPoolExecutor(max_workers=1)
lock = Lock()
current = {"status": "pronto"}
reports = None
firebase_status = "nao_configurado"
firebase_lock = Lock()
firebase_wakeup = Event()


def validate_airtable_url(value):
    if not isinstance(value, str):
        raise ValueError("Informe o link da página Estagiários do Airtable.")
    url = value.strip()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "airtable.com" or not re.fullmatch(
        r"/app[A-Za-z0-9]+/pag[A-Za-z0-9]+/?", parsed.path
    ):
        raise ValueError("Informe o link da página Estagiários do Airtable.")
    return parsed._replace(query="", fragment="").geturl()


def airtable_url():
    try:
        settings = json.loads((PROFILE.parent / "coletor.local.json").read_text(encoding="utf-8-sig"))
        return validate_airtable_url(settings["airtableUrl"])
    except (OSError, ValueError, TypeError, KeyError):
        raise ValueError("Salve o link da página Estagiários no painel local.") from None


def save_airtable_url(value):
    url = validate_airtable_url(value)
    PROFILE.parent.mkdir(parents=True, exist_ok=True)
    path = PROFILE.parent / "coletor.local.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"airtableUrl": url}), encoding="utf-8")
    temp.replace(path)
    return url


def record_event(status, source="", counts=None):
    global firebase_status
    cfg = configuration(PROFILE.parent)
    if not cfg:
        return
    try:
        queue_event(PROFILE.parent / cfg["projectId"], status, source, counts)
        firebase_wakeup.set()
    except (OSError, ValueError):
        firebase_status = "pendente"


def run_sync(stop):
    global firebase_status
    while not stop.is_set():
        with firebase_lock:
            cfg = configuration(PROFILE.parent)
            try:
                firebase_status = sync_pending(PROFILE.parent / cfg.get("projectId", ""), cfg)
            except ImportError:
                firebase_status = "cofre_indisponivel"
            except Exception:
                firebase_status = "pendente"
        firebase_wakeup.wait(30)
        firebase_wakeup.clear()


class LoginRequired(Exception):
    def __init__(self, source):
        self.source = source


def load_schedule():
    try:
        return json.loads((PROFILE.parent / SCHEDULE_FILE_NAME).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_schedule(data):
    PROFILE.parent.mkdir(parents=True, exist_ok=True)
    path = PROFILE.parent / SCHEDULE_FILE_NAME
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    temp.replace(path)


def run_schedule(stop):
    global current, reports
    while not stop.wait(10):
        timestamp = datetime.now()
        today = timestamp.date().isoformat()
        with lock:
            schedule = load_schedule()
            if (
                not schedule.get("hour")
                or schedule.get("last_date") == today
                or timestamp.strftime("%H:%M") < schedule["hour"]
                or current["status"] in {"executando", "validando"}
            ):
                continue
            save_schedule({**schedule, "last_date": today})
            current, reports = {"status": "executando"}, None
        pool.submit(run_job, schedule["contract"], None, schedule.get("settings", {}))


def open_source(page, url, source, login):
    page.goto(url, wait_until="domcontentloaded")
    if source == "Backoffice":
        rj = page.get_by_role("button", name="RJ", exact=True)
        if login:
            rj.click(timeout=20000)
    return page


def wait_for_view(page, element, source, timeout=20000):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    try:
        element.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeout as error:
        target = urlsplit(page.url)
        domain = target.hostname or ""
        textboxes = page.get_by_role("textbox", name=re.compile(r"email|e-mail|username", re.I))
        if domain in {"login.microsoftonline.com", "login.live.com"} or (
            source == "Airtable" and (
                "login" in urlsplit(page.url).path or textboxes.count()
            )
        ) or (
            source == "Backoffice" and domain == "web.ciee.org.br" and target.path.startswith("/login")
        ):
            raise LoginRequired(source) from error
        raise


def save_csv(page, button, directory, filename, expected_column, delimiter):
    with page.expect_download(timeout=60000) as event:
        button.click(timeout=20000)
    download = event.value
    path = directory / filename
    download.save_as(path)
    text = path.read_text(encoding="utf-8-sig")
    headers = next(csv.reader(text.splitlines()[:1], delimiter=delimiter), [])
    if expected_column not in headers:
        raise ValueError(f"O arquivo de {filename} veio sem a coluna {expected_column}.")
    return text


def collect_backoffice(page, contract, directory):
    open_source(page, BACKOFFICE, "Backoffice", login=False)
    rj = page.get_by_role("button", name="RJ", exact=True)
    menu = page.get_by_text("Empresas", exact=True)
    wait_for_view(page, menu.or_(rj).first, "Backoffice")
    if rj.is_visible():
        rj.click()
        # Algumas sessões mostram um botão Microsoft antes de abrir a autenticação.
        sign_in = page.get_by_role("button", name=re.compile("Microsoft|Outlook", re.I))
        if sign_in.count() == 1 and sign_in.is_visible():
            sign_in.click()
    wait_for_view(page, menu, "Backoffice")
    menu.click()
    page.get_by_text("Consultar contratos de empresa", exact=True).click()
    contract_field = page.get_by_placeholder("Digite o número do contrato", exact=True)
    if not contract_field.is_visible():
        advanced = page.get_by_text("Filtros avançados", exact=True)
        if advanced.count() == 1:
            advanced.click()
    contract_field.fill(contract)
    search = page.get_by_role("button", name=re.compile(r"^(Pesquisar|Consultar|Buscar|Filtrar)$", re.I))
    if search.count() == 1 and search.is_visible():
        search.click()
    else:
        contract_field.press("Enter")
    row = page.get_by_role("row").filter(has=page.get_by_text(contract, exact=True))
    wait_for_view(page, row, "Backoffice")
    row.click()
    page.get_by_role("button", name="Menu do contrato").click()
    ativos = page.get_by_text("Ativos", exact=True)
    if not ativos.is_visible():
        page.get_by_text("Contratados", exact=True).click()
    ativos.click()
    export = page.get_by_role("button", name=re.compile(r"Exportar relat[oó]rio", re.I))
    return save_csv(page, export, directory, "backoffice.csv", "CPF_ESTUDANTE", ";")


def collect_airtable(page, directory, url):
    open_source(page, url, "Airtable", login=False)
    menu = page.get_by_text("Estagiários", exact=True)
    wait_for_view(page, menu.first, "Airtable")
    menu.first.click()
    direct = page.get_by_text("Export data as CSV", exact=True)
    if not direct.is_visible():
        more = page.get_by_role("button", name=re.compile(r"^(More|More options|Mais|Mais opções|\.\.\.|…)\s*$", re.I))
        more.click(timeout=15000)
    return save_csv(page, direct, directory, "airtable.csv", "CPF do estag", ",")


def run_job(contract=None, source=None, settings=None):
    global current, reports
    stage = source or "Microsoft / Backoffice"
    try:
        from playwright.sync_api import sync_playwright

        PROFILE.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch_persistent_context(
                str(PROFILE), channel="msedge", headless=False, accept_downloads=True
            )
            browser.set_default_timeout(15000)
            try:
                page = browser.pages[0] if browser.pages else browser.new_page()
                if source:
                    url = BACKOFFICE if source == "Backoffice" else airtable_url()
                    open_source(page, url, source, login=(source == "Backoffice"))
                    with lock:
                        current = {"status": "validando", "fonte": source}
                    # A janela é exclusiva do coletor. Feche-a após concluir o login oficial.
                    while browser.pages:
                        browser.pages[0].wait_for_timeout(500)
                    return
                source_url = airtable_url()
                with TemporaryDirectory(prefix="ciee-coleta-") as temp:
                    directory = Path(temp)
                    ciee = collect_backoffice(page, contract, directory)
                    stage = "Airtable"
                    airtable = collect_airtable(page, directory, source_url)
                counts = aggregate(ciee, airtable, contract, settings or {})
                record_event("concluido", counts=counts)
                with lock:
                    reports = {"ciee": ciee, "airtable": airtable, "settings": {**(settings or {}), "contract": contract}}
                    current = {"status": "concluido", "horario": datetime.now().isoformat(timespec="seconds")}
            finally:
                try:
                    browser.close()
                except Exception:
                    if not source:
                        raise
    except LoginRequired as error:
        record_event("validacao", error.source)
        with lock:
            current = {"status": "validacao", "fonte": error.source}
    except ImportError:
        with lock:
            current = {"status": "erro", "mensagem": "Instale a dependência Playwright para usar o coletor."}
    except Exception as error:
        if not source:
            record_event("erro", "Airtable" if stage == "Airtable" else "Backoffice")
        with lock:
            if source and current["status"] == "validando" and "closed" in str(error).lower():
                current = {"status": "pronto"}
            else:
                current = {
                    "status": "erro",
                    "mensagem": str(error) if isinstance(error, ValueError) else f"A execução parou em {stage}. Verifique a tela do sistema e a sessão do Edge.",
                }
    finally:
        with lock:
            if current["status"] == "validando":
                current = {"status": "pronto"}


class PortalHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def reply(self, code, body, content_type="application/json; charset=utf-8"):
        payload = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        self.wfile.write(payload)

    def local_host(self):
        return self.headers.get("Host") == f"localhost:{PORT}"

    def do_GET(self):
        if not self.local_host():
            self.reply(403, {})
        elif self.path == "/":
            self.reply(200, APP.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/api/status":
            with lock:
                response = dict(current)
            self.reply(200, response)
        elif self.path == "/api/firebase":
            self.reply(200, {"config": configuration(PROFILE.parent), "status": firebase_status})
        elif self.path == "/api/fontes":
            with lock:
                try:
                    url = airtable_url()
                except ValueError:
                    url = ""
            self.reply(200, {"airtableUrl": url})
        elif self.path == "/api/agenda":
            with lock:
                agenda = load_schedule()
            self.reply(200, {"hour": agenda.get("hour", "")})
        elif self.path == "/api/relatorios":
            with lock:
                response = reports if current["status"] == "concluido" else None
            self.reply(200 if response else 404, response or {})
        else:
            self.reply(404, {})

    def do_POST(self):
        global current, reports
        if not self.local_host() or self.headers.get("Origin") != ORIGIN:
            self.reply(403, {})
            return
        if self.path not in {"/api/coletar", "/api/validar", "/api/agenda", "/api/firebase", "/api/fontes"}:
            self.reply(404, {})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096 or self.headers.get_content_type() != "application/json":
                raise ValueError()
            data = json.loads(self.rfile.read(size))
            if self.path == "/api/fontes":
                try:
                    with lock:
                        url = save_airtable_url(data.get("airtableUrl"))
                except ValueError as error:
                    self.reply(400, {"mensagem": str(error)})
                    return
                except OSError:
                    self.reply(500, {"mensagem": "O Windows não permitiu salvar o link do Airtable."})
                    return
                self.reply(200, {"airtableUrl": url})
                return
            if self.path == "/api/firebase":
                token = data.get("refreshToken")
                cfg = configuration(PROFILE.parent)
                if not cfg or not isinstance(token, str) or not 10 < len(token) <= 3500:
                    raise ValueError()
                try:
                    with firebase_lock:
                        authorize(cfg, token)
                except Exception:
                    self.reply(403, {"mensagem": "Conta sem acesso de coleta ou cofre do Windows indisponível."})
                    return
                firebase_wakeup.set()
                self.reply(200, {})
                return
            contract, source = data.get("contract"), data.get("source")
            settings = data.get("settings", {})
            if not isinstance(settings, dict) or any(
                k not in SETTINGS or not isinstance(v, str) or len(v) > 300 for k, v in settings.items()
            ):
                raise ValueError()
            if self.path in {"/api/coletar", "/api/agenda"}:
                if not isinstance(contract, str) or not re.fullmatch(r"[0-9]{1,20}", contract):
                    raise ValueError()
                source = None
            else:
                if source not in {"Backoffice", "Airtable"}:
                    raise ValueError()
                contract = None
        except (ValueError, AttributeError):
            self.reply(400, {"mensagem": "Confira o número do contrato."})
            return
        if self.path == "/api/agenda":
            hour = data.get("hour")
            if not isinstance(hour, str) or (hour and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", hour)):
                self.reply(400, {"mensagem": "Informe um horário válido."})
                return
            with lock:
                previous = load_schedule()
                save_schedule({"hour": hour, "contract": contract, "settings": settings, "last_date": previous.get("last_date")})
            self.reply(200, {"hour": hour})
            return
        response = {"status": "executando"}
        with lock:
            if current["status"] in {"executando", "validando"}:
                self.reply(409, {"mensagem": "Já existe uma operação no coletor."})
                return
            if self.path == "/api/coletar" and "airtableUrl" in data:
                try:
                    response["airtableUrl"] = save_airtable_url(data["airtableUrl"])
                except ValueError as error:
                    self.reply(400, {"mensagem": str(error)})
                    return
                except OSError:
                    self.reply(500, {"mensagem": "O Windows não permitiu salvar o link do Airtable."})
                    return
            current, reports = {"status": "executando"}, None
        pool.submit(run_job, contract, source, settings)
        self.reply(202, response)


if __name__ == "__main__":
    stop = Event()
    with ThreadingHTTPServer((HOST, PORT), PortalHandler) as server:
        Thread(target=run_schedule, args=(stop,), daemon=True).start()
        Thread(target=run_sync, args=(stop,), daemon=True).start()
        print(f"Portal local em {ORIGIN}", flush=True)
        webbrowser.open(ORIGIN)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            firebase_wakeup.set()
