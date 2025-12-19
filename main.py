from __future__ import annotations
from typing import Any, List, Optional, Dict
from flask import Flask, request, jsonify
from googleapiclient.discovery import build
from googleapiclient.discovery import Resource
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from dotenv import load_dotenv
from pydantic import BaseModel

import os
import socket
import re

app: Flask = Flask(__name__)

load_dotenv()

EMAIL_REGEX = re.compile(
    r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
)
SCOPES_ENV: str = os.getenv("SCOPES", "")
SPREADSHEET_ID: str = os.getenv("SPREADSHEET_ID", "")
SCOPES: List[str] = [s.strip() for s in SCOPES_ENV.split(",") if s.strip()]


class AppendRequest(BaseModel):
    range: str = "pag1!A1"
    values: List[List[Any]]


class UpdateRequest(BaseModel):
    range: str
    values: List[List[Any]]


class ValuesResponse(BaseModel):
    values: List[List[Any]]


class GoogleAPIResponse(BaseModel):
    raw: Dict[str, Any]


def getLocalAddress() -> str:
    """Pega o IP local da máquina."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip: str = s.getsockname()[0]
        s.close()
        return local_ip
    except Exception:
        return "localhost"


def authMethod() -> Credentials:
    creds: Optional[Credentials] = None

    if os.path.exists("token.json"):
        try:
            creds = Credentials.from_authorized_user_file("token.json", SCOPES)
        except ValueError:
            print("token.json inválido. Removendo...")
            os.remove("token.json")
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow: InstalledAppFlow = InstalledAppFlow.from_client_secrets_file(
                "credentials.json",
                SCOPES,
            )
            creds = flow.run_local_server(
                port=0,
                access_type="offline",
                prompt="consent",
            )

        with open("token.json", "w") as token:
            token.write(creds.to_json())

    return creds

def is_valid_email(email: str) -> bool:
    email_normalized = email.strip()
    return EMAIL_REGEX.match(email_normalized) is not None

def SheetsService() -> Resource:
    creds: Credentials = authMethod()
    service: Resource = build("sheets", "v4", credentials=creds)
    return service


@app.route("/read", methods=["GET"])
def readData() -> Any:
    service: Resource = SheetsService()
    range_name: str = request.args.get("range", "pag1!A1:D10")
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name,
        )
        .execute()
    )
    values: List[List[Any]] = result.get("values", [])
    response = ValuesResponse(values=values)
    return jsonify(response.model_dump())




class AppendRequest(BaseModel):
    # range agora é a partir da COLUNA **B**, porque a COLUNA A será o ID
    range: str = "pag1!B:B"
    values: List[List[Any]]  # apenas os dados, sem o ID


def get_next_id(service: Any, sheet_name: str = "pag1") -> int:
    range_ids = f"{sheet_name}!A2:A"
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SPREADSHEET_ID, range=range_ids)
        .execute()
    )
    values: List[List[str]] = result.get("values", [])

    if not values:
        return 1  # primeira linha de dados

    last_row: List[str] = values[-1]
    last_id_str: str = last_row[0] if last_row else "0"
    try:
        last_id: int = int(last_id_str)
    except ValueError:
        last_id = 0

    return last_id + 1



class AppendRequest(BaseModel):
    range: str = "pag1!A1"
    values: List[List[Any]]  # [ [nome, sobrenome, idade, email], ... ]


def get_next_id(service: Any, sheet_name: str = "pag1") -> int:
    range_ids = f"{sheet_name}!A2:A"
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SPREADSHEET_ID, range=range_ids)
        .execute()
    )
    values: List[List[str]] = result.get("values", [])

    if not values:
        return 1

    last_row: List[str] = values[-1]
    last_id_str: str = last_row[0] if last_row else "0"
    try:
        last_id: int = int(last_id_str)
    except ValueError:
        last_id = 0

    return last_id + 1


def get_existing_emails(service: Any, sheet_name: str = "pag1") -> set[str]:
    range_emails = f"{sheet_name}!E2:E"
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .get(spreadsheetId=SPREADSHEET_ID, range=range_emails)
        .execute()
    )
    values: List[List[str]] = result.get("values", [])
    print(f"Existing emails fetched: {values}")

    emails: set[str] = set()
    for row in values:
        if not row:
            continue
        email_value = str(row[0]).strip().lower()
        if email_value:
            emails.add(email_value)

    return emails

@app.route("/create", methods=["POST"])
def insertData() -> Any:
    service = SheetsService()

    body_json: Dict[str, Any] = request.get_json(force=True)  # type: ignore[assignment]
    append_request = AppendRequest(**body_json)

    existing_emails = get_existing_emails(service)

    valid_rows: List[List[Any]] = []
    for row in append_request.values:
        
        if len(row) < 4:
            continue
        print(f"Processing row: {row}")

        raw_email = str(row[3]).strip().lower()
        
        if not is_valid_email(raw_email):
            continue

        if raw_email in existing_emails:
            continue

        valid_rows.append(row)
        existing_emails.add(raw_email)

    if not valid_rows:
        return jsonify(
            {
                "inserted": 0,
                "message": "Nenhum registro inserido. Todos os emails já existem ou são inválidos."
            }
        ), 200

    base_id: int = get_next_id(service)
    values_with_ids: List[List[Any]] = []
    for offset, row in enumerate(valid_rows):
        current_id = base_id + offset
        values_with_ids.append([current_id, *row])

    range_name: str = "pag1!A1"

    body_google: Dict[str, Any] = {"values": values_with_ids}
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .append(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name,
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body=body_google,
        )
        .execute()
    )

    return jsonify(
        {
            "inserted": len(values_with_ids),
            "skipped": len(append_request.values) - len(values_with_ids),
            "result": result,
        }
    )





# @app.route("/create", methods=["POST"])
# def insertData() -> Any:
#     service = SheetsService()

#     body_json: Dict[str, Any] = request.get_json(force=True)  
#     append_request = AppendRequest(**body_json)

#     base_id: int = get_next_id(service)

#     values_with_ids: List[List[Any]] = []
#     for offset, row in enumerate(append_request.values):
#         current_id = base_id + offset
#         values_with_ids.append([current_id, *row])

#     range_name: str = "pag1!A1"

#     body_google: Dict[str, Any] = {"values": values_with_ids}
#     result: Dict[str, Any] = (
#         service.spreadsheets()
#         .values()
#         .append(
#             spreadsheetId=SPREADSHEET_ID,
#             range=range_name,
#             valueInputOption="RAW",
#             insertDataOption="INSERT_ROWS",
#             body=body_google,
#         )
#         .execute()
#     )

#     return jsonify(result)


# @app.route("/create", methods=["POST"])
# def insertData() -> Any:
#     service: Resource = SheetsService()

#     # Valida e tipa o body de entrada
#     body_json: Dict[str, Any] = request.get_json(force=True)  # type: ignore[assignment]
#     append_request: AppendRequest = AppendRequest(**body_json)

#     body_google: Dict[str, Any] = {"values": append_request.values}
#     result: Dict[str, Any] = (
#         service.spreadsheets()
#         .values()
#         .append(
#             spreadsheetId=SPREADSHEET_ID,
#             range=append_request.range,
#             valueInputOption="RAW",
#             insertDataOption="INSERT_ROWS",
#             body=body_google,
#         )
#         .execute()
#     )

#     response = GoogleAPIResponse(raw=result)
#     return jsonify(response.model_dump())


@app.route("/update", methods=["PUT"])
def updateData() -> Any:
    service: Resource = SheetsService()

    body_json: Dict[str, Any] = request.get_json(force=True)  # type: ignore[assignment]
    update_request: UpdateRequest = UpdateRequest(**body_json)

    body_google: Dict[str, Any] = {"values": update_request.values}
    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .update(
            spreadsheetId=SPREADSHEET_ID,
            range=update_request.range,
            valueInputOption="RAW",
            body=body_google,
        )
        .execute()
    )

    response = GoogleAPIResponse(raw=result)
    return jsonify(response.model_dump())


@app.route("/delete", methods=["DELETE"])
def deleteData() -> Any:
    service: Resource = SheetsService()
    range_name: str = request.args.get("range", "")

    result: Dict[str, Any] = (
        service.spreadsheets()
        .values()
        .clear(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name,
            body={},
        )
        .execute()
    )

    response = GoogleAPIResponse(raw=result)
    return jsonify(response.model_dump())


if __name__ == "__main__":
    local_ip: str = getLocalAddress()
    print("\n" + "=" * 60)
    print("API Google Sheets iniciada com sucesso!")
    print(f"Endereço local:   http://{local_ip}:5000")
    print(f"Endereço público: http://{local_ip}:5000")
    print(f"Endereço padrão:  http://localhost:5000")
    print("\nRotas disponíveis:")
    print("   GET   /read?range=Sheet1!A1:D10")
    print("   POST  /create")
    print("   PUT   /update")
    print("   DELETE /delete?range=Sheet1!A1:C3")
    print("=" * 60 + "\n")

    app.run(host="0.0.0.0", port=5000, debug=True)
