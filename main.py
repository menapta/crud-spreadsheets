from flask import Flask, request, jsonify
from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from dotenv import load_dotenv
import os
import socket

app = Flask(__name__)


load_dotenv() 

SCOPES = os.getenv("SCOPES")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID")

print(SCOPES)
print(SPREADSHEET_ID)
def getLocalAddress():
    """Pega o IP local da máquina"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        local_ip = s.getsockname()[0]
        s.close()
        return local_ip
    except:
        return 'localhost'
    
def SheetsService():
    creds = authMethod()
    return build('sheets', 'v4', credentials=creds)

def authMethod():
    creds = None

    if os.path.exists('token.json'):
        try:
            creds = Credentials.from_authorized_user_file('token.json', SCOPES)
        except ValueError:
            print("token.json inválido. Removendo...")
            os.remove('token.json')
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            # FORÇAR offline + consent para gerar refresh_token
            flow = InstalledAppFlow.from_client_secrets_file(
                'credentials.json',
                SCOPES
            )
            creds = flow.run_local_server(
                port=0,
                access_type='offline',
                prompt='consent'
            )

        with open('token.json', 'w') as token:
            token.write(creds.to_json())

    return creds


def SheetsService():
    creds = authMethod()
    return build('sheets', 'v4', credentials=creds)

@app.route('/read', methods=['GET'])
def readData():
    service = SheetsService()
    range_name = request.args.get('range', 'pag1!A1:D10')
    result = service.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID,
        range=range_name
    ).execute()
    values = result.get('values', [])
    return jsonify(values)

@app.route('/create', methods=['POST'])
def insertData():
    service = SheetsService()
    range_name = request.json.get('range', 'pag1!A1')
    valores = request.json.get('values', [])
    body = {'values': valores}
    result = service.spreadsheets().values().append(
        spreadsheetId=SPREADSHEET_ID,
        range=range_name,
        valueInputOption='RAW',
        insertDataOption='INSERT_ROWS',
        body=body
    ).execute()
    return jsonify(result)

@app.route('/update', methods=['PUT'])
def updateData():
    service = SheetsService()
    range_name = request.json.get('range')
    valores = request.json.get('values', [])
    body = {'values': valores}
    result = service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=range_name,
        valueInputOption='RAW',
        body=body
    ).execute()
    return jsonify(result)

@app.route('/delete', methods=['DELETE'])
def deleteData():
    service = SheetsService()
    range_name = request.args.get('range')
    result = service.spreadsheets().values().clear(
        spreadsheetId=SPREADSHEET_ID,
        range=range_name,
        body={}
    ).execute()
    return jsonify(result)

if __name__ == '__main__':
    local_ip = getLocalAddress()
    print("\n" + "="*60)
    print("🚀 API Google Sheets CRUD iniciada com sucesso!")
    print(f"📍 Endereço local:   http://{local_ip}:5000")
    print(f"🌐 Endereço público: http://{local_ip}:5000")
    print(f"💻 Endereço padrão:  http://localhost:5000")
    print("\n📋 Rotas disponíveis:")
    print("   GET  /read?range=Sheet1!A1:D10")
    print("   POST /create")
    print("   PUT  /update")
    print("   DELETE /delete?range=Sheet1!A1:C3")
    print("="*60 + "\n")
    
    app.run(host='0.0.0.0', port=5000, debug=True)
