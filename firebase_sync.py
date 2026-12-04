"""Envia apenas totais e estados da coleta com a identidade Firebase do operador."""
import csv
import io
import json
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

CITY = "Cidade (from Cidade) (from empresas)"
FIELDS = {"emComum", "soBackoffice", "soAirtable", "excluidosPorUf", "semUf", "pendencias", "duplicadosBackoffice", "duplicadosAirtable"}
SETTINGS = {"status", "client", "company", "firstDate", "lastDate", "states"}
SERVICE = "CIEE-Conferencia-Firebase"


def parse_csv(text, delimiter, required, source):
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), delimiter=delimiter, strict=True)
    try:
        headers = next(([name.strip() for name in row] for row in reader if any(x.strip() for x in row)), [])
        missing = required.difference(headers)
        if missing:
            raise ValueError(f"{source}: colunas esperadas ausentes no CSV ({', '.join(sorted(missing))}).")
        rightmost_required = max((headers.index(column) for column in required), default=-1)
        for values in reader:
            if not any(value.strip() for value in values):
                continue
            if len(values) <= rightmost_required or any(value.strip() for value in values[len(headers):]):
                raise ValueError(f"{source}: a linha {reader.line_num} do CSV tem colunas inconsistentes.")
            yield {name: values[i].strip() if i < len(values) else "" for i, name in enumerate(headers)}
    except csv.Error as error:
        raise ValueError(f"{source}: o formato do CSV está inválido próximo à linha {reader.line_num}.") from error


def cpf(value):
    digits = re.sub(r"[.\s-]", "", value)
    if not re.fullmatch(r"[0-9]{1,11}", digits):
        return None
    digits = digits.zfill(11)
    if len(set(digits)) == 1:
        return None
    for length in (9, 10):
        total = sum(int(digit) * weight for digit, weight in zip(digits[:length], range(length + 1, 1, -1)))
        if (total * 10 % 11) % 10 != int(digits[length]):
            return None
    return digits


def iso_date(value):
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return value


def aggregate(ciee, airtable, contract, settings):
    states = set(re.findall(r"[^\s,;]+", settings.get("states", "").upper()))
    if any(not re.fullmatch(r"[A-Z]{2}", state) for state in states):
        raise ValueError("UFs inválidas.")
    filters = [
        (column, settings.get(option, "").strip().lower(), convert)
        for column, option, convert in [
            ("Status do Estagiário", "status", str),
            ("Cliente (from Empresa)", "client", str),
            ("Empresa", "company", str),
            ("Primeiro Dia", "firstDate", iso_date),
            ("Último Dia", "lastDate", iso_date),
        ] if settings.get(option)
    ]

    counts_ciee, counts_air = Counter(), Counter()
    pending = excluded = unknown = 0
    for row in parse_csv(ciee, ";", {"CONTRATO_EMPRESA", "CPF_ESTUDANTE"}, "Backoffice CIEE"):
        if row["CONTRATO_EMPRESA"] != contract:
            raise ValueError("Contrato diferente do configurado.")
        key = cpf(row["CPF_ESTUDANTE"])
        if key:
            counts_ciee[key] += 1
        else:
            pending += 1
    for row in parse_csv(airtable, ",", {CITY, "CPF do estag", *(column for column, _, _ in filters)}, "Airtable"):
        if any(convert(row[column]).lower() != value for column, value, convert in filters):
            continue
        state = re.search(r"\(([A-Z]{2})\)$", row[CITY].upper())
        if state and state[1] in states:
            excluded += 1
            continue
        unknown += state is None
        key = cpf(row["CPF do estag"])
        if key:
            counts_air[key] += 1
        else:
            pending += 1
    return {
        "emComum": len(counts_ciee.keys() & counts_air.keys()),
        "soBackoffice": len(counts_ciee.keys() - counts_air.keys()),
        "soAirtable": len(counts_air.keys() - counts_ciee.keys()),
        "excluidosPorUf": excluded,
        "semUf": unknown,
        "pendencias": pending,
        "duplicadosBackoffice": sum(n > 1 for n in counts_ciee.values()),
        "duplicadosAirtable": sum(n > 1 for n in counts_air.values()),
    }


def configuration(folder):
    try:
        local = folder / "firebase-web.local.json"
        config_path = local if local.exists() else Path(__file__).with_name("firebase-web.json")
        data = json.loads(config_path.read_text(encoding="utf-8-sig"))
        project = data["projectId"]
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,29}", project):
            return {}
        if data["authDomain"] != f"{project}.firebaseapp.com":
            return {}
        if not re.fullmatch(r"[\w-]+", data["apiKey"]):
            return {}
        return {key: data[key] for key in ("projectId", "apiKey", "authDomain", "appId") if key in data}
    except (OSError, KeyError, ValueError, TypeError):
        return {}


def windows_vault():
    # Backend explícito para impedir fallback para armazenamento em texto.
    from keyring.backends.Windows import WinVaultKeyring
    return WinVaultKeyring()


def exchange(config, refresh_token):
    url = "https://securetoken.googleapis.com/v1/token?" + urlencode({"key": config["apiKey"]})
    payload = urlencode({"grant_type": "refresh_token", "refresh_token": refresh_token}).encode()
    request = Request(url, data=payload, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(request, timeout=15) as response:
        return json.load(response)


def authorize(config, refresh_token):
    session = exchange(config, refresh_token)
    doc = firestore_url(config, "usuarios_login/" + session["user_id"])
    request = Request(doc, headers={"Authorization": "Bearer " + session["id_token"]})
    with urlopen(request, timeout=15) as response:
        profile = json.load(response)["fields"]
    if not profile.get("ativo", {}).get("booleanValue") or profile.get("perfil", {}).get("stringValue") not in {"coletor", "admin"}:
        raise PermissionError("Conta não autorizada a sincronizar.")
    windows_vault().set_password(SERVICE, config["projectId"], session["refresh_token"])


def firestore_value(value):
    if isinstance(value, int):
        return {"integerValue": str(value)}
    return {"stringValue": value}


def firestore_url(config, path):
    return f"https://firestore.googleapis.com/v1/projects/{config['projectId']}/databases/(default)/documents/{path}"


def queue_event(folder, status, source="", counts=None):
    if status not in {"concluido", "validacao", "erro"}:
        raise ValueError("Status inválido.")
    if source not in {"", "Backoffice", "Airtable"} or (status == "validacao" and not source):
        raise ValueError("Origem inválida.")
    if counts is not None and (set(counts) != FIELDS or any(type(n) is not int or not 0 <= n <= 10_000_000 for n in counts.values())):
        raise ValueError("Resumo inválido.")
    queue = folder / "fila-firebase"
    queue.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    target = queue / f"{now.strftime('%Y%m%d%H%M%S')}-{uuid4().hex}.json"
    record = {"status": status, "fonte": source, "horario": now.isoformat(timespec="seconds")}
    if counts is not None:
        record.update(counts)
    temp = target.with_suffix(".tmp")
    temp.write_text(json.dumps(record), encoding="utf-8")
    temp.replace(target)


def sync_pending(folder, config):
    if not config:
        return "nao_configurado"
    pending = sorted((folder / "fila-firebase").glob("*.json"))
    vault = windows_vault()
    token = vault.get_password(SERVICE, config["projectId"])
    if not token:
        return "login_necessario"
    if not pending:
        return "sincronizado"
    try:
        session = exchange(config, token)
        vault.set_password(SERVICE, config["projectId"], session["refresh_token"])
        auth = {"Authorization": "Bearer " + session["id_token"], "Content-Type": "application/json"}
        for path in pending:
            record = json.loads(path.read_text(encoding="utf-8"))
            fields = {"uid": firestore_value(session["user_id"]), "horario": {"timestampValue": record["horario"]}}
            for key in FIELDS | {"status", "fonte"}:
                if key in record:
                    fields[key] = firestore_value(record[key])
            target = firestore_url(config, "conferencias/" + path.stem)
            request = Request(target, method="PATCH", headers=auth, data=json.dumps({"fields": fields}).encode())
            with urlopen(request, timeout=15):
                pass
            path.unlink(missing_ok=True)
    except HTTPError as error:
        return "login_necessario" if error.code in {400, 401, 403} else "pendente"
    except OSError:
        return "pendente"
    return "sincronizado"
