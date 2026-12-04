"""Painel local e coletor de CSVs do Backoffice CIEE e Airtable."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from urllib.parse import urlsplit
import csv
import errno
import json
import os
import re
import webbrowser

from firebase_sync import SETTINGS, aggregate, authorize, configuration, queue_event, sync_pending

BACKOFFICE = "https://web.ciee.org.br/login/backoffice"
BACKOFFICE_ADMIN = "https://web.ciee.org.br/admin"
BACKOFFICE_CONTRACTS = BACKOFFICE_ADMIN + "/empresa/gerenciar/contrato"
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
stop = Event()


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
                or current["status"] in {"executando", "validando", "aguardando_csv"}
                or current.get("janelaAberta")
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


def login_view(page, source):
    target = urlsplit(page.url)
    domain = target.hostname or ""
    if domain in {"login.microsoftonline.com", "login.live.com", "login.microsoft.com"}:
        return True
    if source == "Backoffice":
        return domain == "web.ciee.org.br" and (
            target.path == "/login" or target.path.startswith("/login/")
        )
    emails = page.get_by_role("textbox", name=re.compile(r"email|e-mail|username", re.I))
    return "login" in target.path or emails.count() > 0


def wait_for_view(page, element, source, timeout=20000):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    try:
        element.wait_for(state="visible", timeout=timeout)
    except PlaywrightTimeout as error:
        if login_view(page, source):
            raise LoginRequired(source) from error
        raise


@contextmanager
def source_step(page, source, label):
    from playwright.sync_api import Error as PlaywrightError

    try:
        yield
    except PlaywrightError as error:
        if login_view(page, source):
            raise LoginRequired(source) from error
        name = "Backoffice CIEE" if source == "Backoffice" else source
        raise ValueError(f"{name}: não foi possível {label}.") from error


def download_from(page, button):
    with page.expect_download(timeout=60000) as event:
        button.click(timeout=20000)
    return event.value


def save_csv(page, button, directory, filename, expected_column, delimiter):
    return read_csv_download(download_from(page, button), directory, filename, expected_column, delimiter)


def read_csv_download(download, directory, filename, expected_column, delimiter):
    path = directory / filename
    download.save_as(path)
    text = path.read_text(encoding="utf-8-sig")
    headers = next(csv.reader(text.splitlines()[:1], delimiter=delimiter), [])
    if expected_column not in headers:
        raise ValueError(f"O arquivo de {filename} veio sem a coluna {expected_column}.")
    return text


def collect_backoffice(page, contract, directory):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    with source_step(page, "Backoffice", "abrir o ambiente administrativo"):
        page.goto(BACKOFFICE_ADMIN, wait_until="domcontentloaded")
        if login_view(page, "Backoffice"):
            raise LoginRequired("Backoffice")
        menu = page.get_by_text("Empresas", exact=True)
        wait_for_view(page, menu, "Backoffice")

    contract_field = page.locator("#contratoId-input")
    filter_toggle = page.locator("button.btn-filtro-avancado")
    filters_heading = page.get_by_role("heading", name="Filtrar por:", exact=True)
    with source_step(page, "Backoffice", "abrir Consultar contratos de empresa"):
        consultation = page.get_by_role("link", name="Consultar contratos de empresa", exact=True)
        try:
            if not consultation.is_visible():
                menu.click(timeout=8000)
            consultation.click(timeout=8000)
            wait_for_view(page, filter_toggle, "Backoffice")
        except PlaywrightTimeout:
            if login_view(page, "Backoffice"):
                raise LoginRequired("Backoffice") from None
            page.goto(BACKOFFICE_CONTRACTS, wait_until="domcontentloaded")
            wait_for_view(page, filter_toggle, "Backoffice")

    with source_step(page, "Backoffice", "abrir o menu de filtros da consulta"):
        if not filters_heading.is_visible():
            filter_toggle.click(timeout=30000)
        wait_for_view(page, filters_heading, "Backoffice")

    with source_step(page, "Backoffice", "clicar e preencher o campo Número do contrato"):
        wait_for_view(page, contract_field, "Backoffice")
        contract_field.click()
        if contract_field.input_value():
            contract_field.press("Control+a")
            contract_field.press("Backspace")
        contract_field.press_sequentially(contract, delay=50)
        if contract_field.input_value().strip() != contract:
            raise ValueError("Backoffice CIEE: o campo Número do contrato não aceitou todos os dígitos.")

    with source_step(page, "Backoffice", "aplicar o filtro e encontrar o contrato"):
        page.get_by_role("button", name="Aplicar filtros", exact=True).click()
        filters_heading.wait_for(state="hidden")
        row = page.get_by_role("row").filter(has=page.get_by_text(contract, exact=True)).first
        wait_for_view(page, row, "Backoffice")
        row.click()

    with source_step(page, "Backoffice", "abrir Contratados → Ativos"):
        page.get_by_role("button", name="Menu do contrato").click()
        ativos = page.get_by_text("Ativos", exact=True)
        if not ativos.is_visible():
            page.get_by_text("Contratados", exact=True).click()
        ativos.click()

    with source_step(page, "Backoffice", "baixar o CSV em Exportar relatório"):
        export = page.get_by_role("button", name=re.compile(r"Exportar relat[oó]rio", re.I))
        return save_csv(page, export, directory, "backoffice.csv", "CPF_ESTUDANTE", ";")


def airtable_filter_selection(page, anchor):
    return page.evaluate(
        r"""anchor => {
            if (!anchor) return [];
            const text = new Set();
            const y = anchor.y + anchor.height / 2;
            for (const fraction of [0.2, 0.5, 0.8]) {
                const x = anchor.x + anchor.width * fraction;
                for (const hit of document.elementsFromPoint(x, y)) {
                    for (let node = hit, depth = 0; node && depth < 6; node = node.parentElement, depth++) {
                        const box = node.getBoundingClientRect();
                        if (box.height > Math.max(anchor.height + 15, 54) || box.width > 540) break;
                        for (const value of [node.getAttribute('aria-label'), node.innerText]) {
                            if (value) text.add(value.normalize('NFC')
                                .replace(/[×✕✖⌄▾\u200b\ufeff]/g, '').trim().replace(/\s+/g, ' '));
                        }
                    }
                }
            }
            return [...text];
        }""",
        anchor,
    )


def airtable_filter_option(page, anchor, wanted):
    controls = page.locator('input[type="checkbox"]:visible, [role="checkbox"]:visible, [role="option"]:visible')
    match = controls.evaluate_all(
        r"""(items, {anchor, wanted}) => {
            if (!anchor) return null;
            const normalize = text => text.normalize('NFC').trim().replace(/\s+/g, ' ').toLocaleLowerCase('pt-BR');
            let target = null;
            items.forEach((item, index) => {
                const box = item.getBoundingClientRect();
                if (box.left < anchor.x - 24 || box.left > anchor.x + 230
                    || box.top < anchor.y + anchor.height - 3 || box.top > anchor.y + anchor.height + 360) return;
                const wrapper = item.closest('label, [role="option"], [role="checkbox"]') || item.parentElement;
                const names = [item.getAttribute('aria-label'), item.labels?.[0]?.innerText,
                    wrapper.getAttribute('aria-label'), wrapper.innerText];
                if (!names.some(name => name && normalize(name) === normalize(wanted))) return;
                const selected = item.checked === true || item.getAttribute('aria-checked') === 'true'
                    || item.getAttribute('aria-selected') === 'true' || item.dataset.state === 'checked'
                    || Boolean(wrapper.querySelector('input:checked, [aria-checked="true"]'));
                if (!target || selected) target = {index, selected};
            });
            return target;
        }""",
        {"anchor": anchor, "wanted": wanted},
    )
    return (controls.nth(match["index"]), match["selected"]) if match else (None, False)


def apply_airtable_filter(page, label, wanted):
    wanted = " ".join(wanted.split())
    if not wanted:
        return

    chip_name = re.compile(rf"^{re.escape(label)}(?:\s*(?:(?:is|é|está)\b|=|:).*)?$", re.I | re.S)
    chip = page.get_by_role("button", name=chip_name).or_(page.get_by_text(chip_name)).filter(visible=True).first
    expected = re.compile(
        rf"^{re.escape(label)}\s*(?:(?:is|é|está|=|:)\s*)?{re.escape(wanted)}$", re.I
    )
    with source_step(page, "Airtable", f"localizar o filtro {label}"):
        wait_for_view(page, chip, "Airtable")
        anchor = chip.bounding_box()
        if any(expected.fullmatch(text) for text in airtable_filter_selection(page, anchor)):
            return

    with source_step(page, "Airtable", f"selecionar a opção do filtro {label}"):
        chip.click()
        search = None
        if label == "Cliente":
            search = page.get_by_placeholder(re.compile(r"^(Find a client|Pesquisar cliente)$", re.I)).filter(visible=True).first
            if search.is_visible():
                search.fill(wanted)

        option_text = page.get_by_text(wanted, exact=True).filter(visible=True)
        for _ in range(22):
            option, selected = airtable_filter_option(page, anchor, wanted)
            if option is not None:
                if not selected:
                    option.click()
                break
            visible_option = option_text.evaluate_all(
                """(items, anchor) => {
                    if (!anchor) return null;
                    const index = items.findIndex(element => {
                        const box = element.getBoundingClientRect();
                        return box.left >= anchor.x - 24 && box.left <= anchor.x + 220
                            && box.top >= anchor.y + anchor.height - 3
                            && box.top <= anchor.y + anchor.height + 320;
                    });
                    if (index < 0) return null;
                    const row = items[index].closest('label, [role="option"], [role="checkbox"]') || items[index].parentElement;
                    const selected = row.getAttribute('aria-checked') === 'true'
                        || row.getAttribute('aria-selected') === 'true' || row.dataset.state === 'checked'
                        || Boolean(row.querySelector('input:checked, [aria-checked="true"]'));
                    return {index, selected};
                }""",
                anchor,
            )
            if visible_option is not None:
                if not visible_option["selected"]:
                    option_text.nth(visible_option["index"]).click()
                break
            page.wait_for_timeout(300)
        else:
            raise ValueError(f"Airtable: não encontrei a opção configurada no filtro {label}.")

    with source_step(page, "Airtable", f"confirmar a seleção do filtro {label}"):
        # O chip é reconstruído após a seleção, mas continua no mesmo ponto da barra.
        for _ in range(22):
            if any(expected.fullmatch(text) for text in airtable_filter_selection(page, anchor)):
                page.keyboard.press("Escape")
                break
            page.wait_for_timeout(300)
        else:
            raise ValueError(f"Airtable: não consegui confirmar o filtro {label} antes de exportar.")

        for _ in range(10):
            if any(expected.fullmatch(text) for text in airtable_filter_selection(page, anchor)):
                return
            page.wait_for_timeout(300)
        raise ValueError(f"Airtable: não consegui confirmar o filtro {label} antes de exportar.")


def collect_airtable(page, directory, url, settings):
    global current
    with source_step(page, "Airtable", "abrir a página Estagiários"):
        open_source(page, url, "Airtable", login=False)
        if login_view(page, "Airtable"):
            raise LoginRequired("Airtable")

    try:
        apply_airtable_filter(page, "Status", settings.get("status", ""))
        apply_airtable_filter(page, "Cliente", settings.get("client", ""))
        with lock:
            current = {"status": "executando", "mensagem": "Filtros do Airtable conferidos. Abrindo o menu de exportação."}
        export = airtable_export_control(page)
        with source_step(page, "Airtable", "baixar o CSV"):
            download = download_from(page, export)
    except ValueError as error:
        download = wait_airtable_export(page, str(error))

    return read_csv_download(download, directory, "airtable.csv", "CPF do estag", ",")


def airtable_export_control(page):
    export = page.get_by_text(re.compile(
        r"^(Export data as CSV|Download data|Exportar dados como CSV|Baixar dados)$", re.I
    )).filter(visible=True).first
    grid = page.get_by_text(re.compile(r"^(Grid|Grade)$", re.I)).filter(visible=True).first
    sort = page.get_by_text(re.compile(r"^(Sort|Ordenar|Classificar)(?:\s*[0-9]+)?$", re.I)).filter(visible=True).first
    with source_step(page, "Airtable", "abrir o menu à direita da lupa"):
        wait_for_view(page, export.or_(grid).or_(sort).first, "Airtable")
        if not export.is_visible():
            anchor = (grid if grid.is_visible() else sort).bounding_box()
            position = page.evaluate(
                r"""anchor => {
                    if (!anchor) return null;
                    const y = anchor.y + anchor.height / 2;
                    const xMin = anchor.x + anchor.width;
                    const xMax = document.documentElement.clientWidth - 8;
                    const buttons = 'button,[role=button],[aria-haspopup],[tabindex]';
                    const menuLabel = /(?:ellips|dots|more|menu|mais opç|ações da página|\.{2,3}|…)/i;
                    let rightmost = null;
                    for (let x = xMax; x > xMin; x -= 4) {
                        for (const node of document.elementsFromPoint(x, y)) {
                            const control = node.closest(buttons) ||
                                (getComputedStyle(node).cursor === 'pointer' ? node.closest('div,span,svg') : null);
                            if (!control || control.matches(':disabled,[aria-disabled=true]')) continue;
                            const box = control.getBoundingClientRect();
                            if (box.left < xMin || box.width < 10 || box.width > 64 || box.height < 10
                                || box.height > 58 || Math.abs(box.top + box.height / 2 - y) > 16) continue;
                            const label = [
                                control.getAttribute('aria-label'), control.getAttribute('title'),
                                control.getAttribute('data-testid'), control.textContent,
                                node.getAttribute('data-icon'), node.getAttribute('data-testid')
                            ].filter(Boolean).join(' ').trim();
                            if (/search|pesquis|busca/i.test(label)) continue;
                            const center = {x: box.left + box.width / 2, y: box.top + box.height / 2};
                            if (menuLabel.test(label)) return center;
                            if (!rightmost) rightmost = center;
                        }
                    }
                    return rightmost;
                }""",
                anchor,
            )
            if not position:
                raise ValueError("Airtable: não encontrei o menu à direita da lupa.")
            page.mouse.click(position["x"], position["y"])

    with source_step(page, "Airtable", "localizar Export data as CSV"):
        wait_for_view(page, export, "Airtable")
    return export


def wait_airtable_export(page, reason):
    from playwright.sync_api import Error as PlaywrightError

    global current
    downloads = []

    def receive_csv(download):
        if download.suggested_filename.lower().endswith(".csv"):
            downloads.append(download)

    page.on("download", receive_csv)
    with lock:
        current = {"status": "aguardando_csv", "fonte": "Airtable", "mensagem": reason}
    try:
        while not downloads and not stop.is_set() and not page.is_closed():
            page.wait_for_timeout(400)
        if downloads:
            return downloads[0]
    except PlaywrightError:
        if not page.is_closed():
            raise
    finally:
        page.remove_listener("download", receive_csv)

    raise ValueError("Airtable: a espera terminou antes de o coletor receber o CSV.")


def keep_failed_window(browser, state):
    from playwright.sync_api import Error as PlaywrightError

    try:
        while not stop.is_set():
            with lock:
                if current is not state:
                    return
            pages = browser.pages
            if not pages:
                return
            pages[-1].wait_for_timeout(400)
    except PlaywrightError:
        return
    finally:
        with lock:
            state.pop("janelaAberta", None)


def run_job(contract=None, source=None, settings=None):
    global current, reports
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError:
        with lock:
            current = {"status": "erro", "mensagem": "Instale a dependência Playwright para usar o coletor."}
        return

    with lock:
        job_state = current
    stage = "abertura do Edge"
    try:
        PROFILE.parent.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch_persistent_context(
                str(PROFILE), channel="msedge", headless=False, accept_downloads=True
            )
            try:
                browser.set_default_timeout(15000)
                page = browser.pages[0] if browser.pages else browser.new_page()
                stage = source or "Backoffice"
                if source:
                    url = BACKOFFICE if source == "Backoffice" else airtable_url()
                    open_source(page, url, source, login=(source == "Backoffice"))
                    with lock:
                        current = {"status": "validando", "fonte": source}
                    while not stop.is_set():
                        pages = browser.pages
                        if not pages:
                            break
                        pages[0].wait_for_timeout(500)
                    return
                source_url = airtable_url()
                with TemporaryDirectory(prefix="ciee-coleta-") as temp:
                    directory = Path(temp)
                    ciee = collect_backoffice(page, contract, directory)
                    stage = "Airtable"
                    airtable = collect_airtable(page, directory, source_url, settings or {})
                counts = aggregate(ciee, airtable, contract, settings or {})
                record_event("concluido", counts=counts)
                with lock:
                    reports = {"ciee": ciee, "airtable": airtable, "settings": {**(settings or {}), "contract": contract}}
                    current = {"status": "concluido", "horario": datetime.now().isoformat(timespec="seconds")}
            except LoginRequired as error:
                record_event("validacao", error.source)
                state = {"status": "validacao", "fonte": error.source, "janelaAberta": True}
                with lock:
                    current = state
                keep_failed_window(browser, state)
            except Exception as error:
                if source and current["status"] == "validando" and "closed" in str(error).lower():
                    return
                if not source:
                    record_event("erro", "Airtable" if stage == "Airtable" else "Backoffice")
                state = {
                    "status": "erro",
                    "fonte": stage if stage in {"Backoffice", "Airtable"} else None,
                    "mensagem": str(error) if isinstance(error, ValueError) else f"A execução parou na etapa de {stage}.",
                    "janelaAberta": True,
                }
                with lock:
                    current = state
                keep_failed_window(browser, state)
            finally:
                try:
                    browser.close()
                except PlaywrightError:
                    pass
    except Exception:
        with lock:
            if current is job_state:
                current = {"status": "erro", "mensagem": "Não foi possível abrir a janela do Edge usada pelo coletor."}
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
        path = urlsplit(self.path).path
        if not self.local_host():
            self.reply(403, {})
        elif path == "/":
            self.reply(200, APP.read_bytes(), "text/html; charset=utf-8")
        elif path == "/excel.js":
            self.reply(200, APP.with_name("excel.js").read_bytes(), "text/javascript; charset=utf-8")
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
            if current["status"] in {"executando", "validando", "aguardando_csv"}:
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
    try:
        server = ThreadingHTTPServer((HOST, PORT), PortalHandler)
    except OSError as error:
        if error.errno != errno.EADDRINUSE and getattr(error, "winerror", None) != 10048:
            raise
        raise SystemExit("Ja existe um painel em localhost:8765. Feche a janela preta do coletor anterior e execute este iniciador novamente.")

    with server:
        Thread(target=run_schedule, args=(stop,), daemon=True).start()
        Thread(target=run_sync, args=(stop,), daemon=True).start()
        print(f"Portal local em {ORIGIN}", flush=True)
        webbrowser.open(f"{ORIGIN}/?relatorio=rj-autonomos")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            firebase_wakeup.set()
