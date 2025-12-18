python -m venv venv
source venv/bin/activate  # Linux/macOS
venv\Scripts\activate     # Windows
pip install -r requirements.txt

python main.py

1. Acesse: https://console.cloud.google.com/
2. Crie um novo projeto ou selecione um existente
3. Vá em "APIs e Serviços" > "Biblioteca"
4. Busque "Google Sheets API" e ative
5. Vá em "Credenciais" > "Criar Credenciais" > "ID do cliente OAuth 2.0"


https://console.cloud.google.com/
→ Seu projeto → APIs e Serviços → Credenciais
→ Clique no seu "ID do cliente OAuth 2.0"
2. Adicione os URIs de redirecionamento
text
URIs de redirecionamento autorizados:
✅ http://localhost:8080/          ← Porta PADRÃO do OAuth
✅ http://localhost:5000/          ← Porta do Flask  
✅ http://localhost/               ← Fallback

=====================================================================================
Para rodar em produção (Heroku, etc.) sem abrir navegador e aceitar requisições externas com token no header, você precisa de duas camadas:

Autenticação do servidor com o Google Sheets → usar Service Account, não OAuth interativo.

Autenticação dos clientes da sua API → usar um token próprio (por exemplo JWT) no header Authorization.

1. Trocar para Service Account (server‑to‑server)
Para produção, o ideal é usar conta de serviço, que autentica sozinha, sem login humano.​

Passos resumidos:

No Google Cloud:

APIs e serviços → Credenciais → Criar credenciais → Conta de serviço.

Crie a conta, depois entre nela → aba Chaves → Adicionar chave → Criar nova chave → JSON.

Baixe o JSON (ex.: service-account.json).

Na planilha Google Sheets:

Clique em Compartilhar.

Adicione o e‑mail da conta de serviço (algo como sheets-access@seu-projeto.iam.gserviceaccount.com) como Editor.​

No código, use a conta de serviço:

python
from google.oauth2.service_account import Credentials as ServiceAccountCreds

SCOPES = ['https://www.googleapis.com/auth/spreadsheets']

def service_sheets():
    creds = ServiceAccountCreds.from_service_account_file(
        'service-account.json',
        scopes=SCOPES
    )
    return build('sheets', 'v4', credentials=creds)
Não precisa mais de token.json nem fluxo OAuth.

Em produção (Heroku), coloque o JSON da service account em variável de ambiente e grave em arquivo na subida ou use buildpack próprio.​

2. Proteger a API com token no header
Para exigir um token no header Authorization: Bearer <TOKEN_DO_CLIENTE>, você pode usar JWT com flask-jwt-extended.​

Instale:

bash
pip install flask-jwt-extended
Configure no Flask:

python
from flask_jwt_extended import JWTManager, jwt_required, create_access_token, get_jwt_identity

app = Flask(__name__)
app.config["JWT_SECRET_KEY"] = "sua_chave_secreta_forte"  # use env var em produção
jwt = JWTManager(app)

@app.route("/login", methods=["POST"])
def login():
    data = request.get_json()
    # aqui você pode validar usuário/senha se quiser
    if data.get("api_key") != "SUA_API_KEY_SECRETA":
        return jsonify({"msg": "credenciais inválidas"}), 401
    access_token = create_access_token(identity="usuario_api")
    return jsonify(access_token=access_token)

# proteger seus endpoints
@app.route('/create', methods=['POST'])
@jwt_required()
def criar_dados():
    service = service_sheets()
    ...
Chamando de fora:

Primeiro pega o token:

bash
curl -X POST http://sua-api/login \
  -H "Content-Type: application/json" \
  -d '{"api_key": "SUA_API_KEY_SECRETA"}'
Resposta:

json
{"access_token": "eyJ0eXAiOiJKV1QiLCJhbGciOi..."}
Depois usa esse token no header:

bash
curl -X POST http://sua-api/create \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer SEU_ACCESS_TOKEN_AQUI" \
  -d '{
    "range": "Planilha1!A1",
    "values": [["teste", "ok"]]
  }'
Assim:

O e‑mail fixo que acessa a planilha é o da service account (sempre autenticada no backend).

Os clientes externos só precisam de um token JWT para chamar sua API; eles nunca veem credenciais do Google.

Esse modelo funciona bem tanto em Heroku quanto em qualquer outro ambiente de produção.​

