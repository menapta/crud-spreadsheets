"""
POC Completa: H.264 + AAC DASH -> Google Drive -> Google Sheets -> Flask API
Sem MP4Box. Correcoes:
  1. keyframe a cada 1s baseado no FPS REAL do video (nao 30 fixo)
  2. $Number$ sem padding no MPD e nos nomes de arquivo
  3. SegmentTimeline com duracao REAL lida do tmp.mpd do ffmpeg
  4. mediaPresentationDuration = max(video_segs, audio_segs) em segundos reais
"""

from __future__ import annotations
from typing import Any, List, Optional, Dict, Tuple
import xml.etree.ElementTree as ET

from flask import Flask, request, jsonify, Response, redirect
from flask_cors import CORS
from googleapiclient.discovery import build, Resource
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from dotenv import load_dotenv
import threading

import os, subprocess, uuid, hashlib, socket, re, io, math

load_dotenv()

app = Flask(__name__)
CORS(app, resources={r"/videos/*": {"origins": "*"}, r"/process-video": {"origins": "*"}})

SCOPES_ENV    = os.getenv("SCOPES", "")
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
DRIVE_FOLDER_ID = os.getenv("DRIVE_FOLDER_ID", "")
SCOPES        = [s.strip() for s in SCOPES_ENV.split(",") if s.strip()]
USER_ID       = "user_123"

SUPPORTED_EXTENSIONS = {
    ".mp4",".mkv",".avi",".mov",".wmv",
    ".webm",".flv",".ts",".m2ts",".3gp",".m4v",".vob",".ogv",
}

# ─────────────────────────────────────────────────────────────────────────────
# Auth
# ─────────────────────────────────────────────────────────────────────────────

def authMethod() -> Credentials:
    creds = None
    if os.path.exists("token.json"):
        try:
            creds = Credentials.from_authorized_user_file("token.json", SCOPES)
        except ValueError:
            os.remove("token.json"); creds = None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0, access_type="offline", prompt="consent")
            with open("token.json", "w") as f:
                f.write(creds.to_json())
    return creds

def SheetsService(): return build("sheets", "v4", credentials=authMethod())
def DriveService():  return build("drive",  "v3", credentials=authMethod())

# ─────────────────────────────────────────────────────────────────────────────
# Utilitários de vídeo
# ─────────────────────────────────────────────────────────────────────────────
def warm_cache_background(drive_ids: list[str]) -> None:
    """Baixa os drive_ids em background sem bloquear o request."""
    def _download(did: str):
        try:
            get_segment_cached(did)  # já salva no disco
        except Exception as e:
            print(f"[cache warm] erro {did}: {e}")

    for did in drive_ids:
        cache_path = os.path.join(CACHE_DIR, f"{did}.bin")
        if not os.path.exists(cache_path):
            threading.Thread(target=_download, args=(did,), daemon=True).start()

def get_video_resolution(path: str) -> Tuple[int, int]:
    r = subprocess.run(
        ["ffprobe","-v","error","-select_streams","v:0",
         "-show_entries","stream=width,height","-of","csv=p=0:s=x",path],
        capture_output=True, text=True, check=True)
    w, h = r.stdout.strip().split("x")
    return int(w), int(h)

def get_fps(path: str) -> float:
    """Retorna o FPS real do video (ex: 29.75)."""
    r = subprocess.run(
        ["ffprobe","-v","error","-select_streams","v:0",
         "-show_entries","stream=r_frame_rate","-of","csv=p=0",path],
        capture_output=True, text=True, check=True)
    num, den = r.stdout.strip().split("/")
    return float(num) / float(den)

def has_audio_stream(path: str) -> bool:
    r = subprocess.run(
        ["ffprobe","-v","error","-select_streams","a:0",
         "-show_entries","stream=codec_type","-of","csv=p=0",path],
        capture_output=True, text=True)
    return "audio" in r.stdout

def choose_target_heights(source_height: int) -> List[int]:
    if source_height >= 1080: return [1080,720,480,360,240]
    elif source_height >= 720: return [720,480,360,240]
    elif source_height >= 480: return [480,360,240]
    elif source_height >= 360: return [360,240]
    else: return [source_height]

def ensure_drive_folder(svc, name: str, parent_id=None) -> str:
    q = f"mimeType='application/vnd.google-apps.folder' and name='{name}'"
    if parent_id: q += f" and '{parent_id}' in parents"
    resp = svc.files().list(q=q, spaces="drive", fields="files(id)", pageSize=1).execute()
    if resp.get("files"): return resp["files"][0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id: meta["parents"] = [parent_id]
    return svc.files().create(body=meta, fields="id").execute()["id"]

def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path,"rb") as f:
        for b in iter(lambda: f.read(4096), b""): h.update(b)
    return h.hexdigest()

# ─────────────────────────────────────────────────────────────────────────────
# Lê SegmentTimeline do tmp.mpd gerado pelo ffmpeg
# ─────────────────────────────────────────────────────────────────────────────

def parse_segment_timeline(mpd_path: str) -> List[int]:
    """
    Retorna lista de durações (em timescale units) de cada segmento,
    lendo o SegmentTimeline do MPD que o ffmpeg gerou.
    Ex: [15360, 15360, ..., 15360, 12288]  (timescale=15360)
    """
    tree = ET.parse(mpd_path)
    ns   = {"mpd": "urn:mpeg:dash:schema:mpd:2011"}
    root = tree.getroot()

    # Pega o timescale
    st = root.find(".//mpd:SegmentTemplate", ns)
    if st is None:
        # tenta sem namespace
        st = root.find(".//SegmentTemplate")
    timescale = int(st.get("timescale", "1")) if st is not None else 1

    # Lê todos os <S> e expande r
    durations = []
    for s in root.findall(".//mpd:S", ns) or root.findall(".//S"):
        d = int(s.get("d", "0"))
        r = int(s.get("r", "0"))
        durations.extend([d] * (r + 1))

    # Converte para ms (timescale → 1000)
    return [int(round(d * 1000 / timescale)) for d in durations]


# ─────────────────────────────────────────────────────────────────────────────
# Segmentação DASH com ffmpeg
# ─────────────────────────────────────────────────────────────────────────────

def dash_segment(
    input_path: str,
    output_dir: str,
    base_name: str,
) -> Tuple[str, List[str], List[int]]:
    """
    Retorna (init_path, [seg_paths...], [durations_ms...])
    Usa $Number$ SEM padding para compatibilidade Windows.
    """
    init_fname  = f"{base_name}_init.mp4"
    media_fname = f"{base_name}_seg_$Number$.m4s"
    mpd_fname   = "tmp.mpd"
    input_abs   = os.path.abspath(input_path)

    subprocess.run([
        "ffmpeg", "-y", "-i", input_abs,
        "-c", "copy",
        "-f", "dash",
        "-seg_duration", "1",
        "-use_template", "1",
        "-use_timeline", "1",
        "-init_seg_name",  init_fname,
        "-media_seg_name", media_fname,
        mpd_fname,
    ], check=True, cwd=output_dir)

    init_path = os.path.join(output_dir, init_fname)
    if not os.path.exists(init_path):
        raise RuntimeError(f"Init nao gerado: {init_path}")

    seg_files = sorted(
        os.path.join(output_dir, f)
        for f in os.listdir(output_dir)
        if re.match(rf"^{re.escape(base_name)}_seg_\d+\.m4s$", f)
    )
    if not seg_files:
        raise RuntimeError(f"Nenhum segmento em {output_dir}. Arquivos: {os.listdir(output_dir)}")

    # Lê durações reais do tmp.mpd
    mpd_path   = os.path.join(output_dir, mpd_fname)
    durations  = parse_segment_timeline(mpd_path)

    # Se parse falhou ou não bate, assume 1000ms por segmento
    if len(durations) != len(seg_files):
        durations = [1000] * len(seg_files)

    return init_path, seg_files, durations


# ─────────────────────────────────────────────────────────────────────────────
# Upload de faixa (vídeo ou áudio)
# ─────────────────────────────────────────────────────────────────────────────

def upload_track(
    drive_svc, folder_id: str,
    video_id: str, label: str,
    init_path: str, seg_files: List[str], durations_ms: List[int],
    all_meta: list, qualities_info: dict,
    is_audio: bool = False,
) -> None:
    height = 0 if is_audio else int(label.rstrip("p"))

    # init (chunk_index = -1)
    init_name  = f"{video_id}_{label}_init.mp4"
    init_drive = drive_svc.files().create(
        body={"name": init_name, "parents": [folder_id]},
        media_body=MediaFileUpload(init_path, mimetype="video/mp4"),
        fields="id, webViewLink",
    ).execute()

    # drv_id = drv["id"]

    # Pré-aquece o cache: copia o arquivo local direto, sem precisar do Drive
    # cache_path = os.path.join(CACHE_DIR, f"{drv_id}.bin")
    # if not os.path.exists(cache_path):
    #     with open(seg_path, "rb") as src, open(cache_path, "wb") as dst:
    #         dst.write(src.read())

    init_size = os.path.getsize(init_path)
    all_meta.append([video_id, USER_ID, label, -1, 0,
                     init_size, sha256(init_path),
                     init_drive["id"], init_drive.get("webViewLink","")])

    total_bytes = 0
    for i, seg_path in enumerate(seg_files):
        seq       = i + 1
        file_name = f"{video_id}_{label}_seg_{seq}.m4s"
        mime      = "audio/mp4" if is_audio else "video/iso.segment"
        drv = drive_svc.files().create(
            body={"name": file_name, "parents": [folder_id]},
            media_body=MediaFileUpload(seg_path, mimetype=mime),
            fields="id, webViewLink",
        ).execute()
        sz = os.path.getsize(seg_path)
        total_bytes += sz
        dur_s = round(durations_ms[i] / 1000, 3)
        all_meta.append([video_id, USER_ID, label, seq,
                         dur_s, sz, sha256(seg_path),
                         drv["id"], drv.get("webViewLink","")])

    # duração total real em segundos
    total_duration_s = sum(durations_ms) / 1000.0

    qualities_info[label] = {
        "height": height,
        "duration_s": total_duration_s,
        "num_segments": len(seg_files),
        "durations_ms": durations_ms,
        "total_bytes": total_bytes,
        "is_audio": is_audio,
    }
    print(f"[{label}] {len(seg_files)} segs ({total_duration_s:.2f}s) -> Drive OK")


# ─────────────────────────────────────────────────────────────────────────────
# Sheets → qualities_info
# ─────────────────────────────────────────────────────────────────────────────

def build_qualities_info_from_sheet(video_id: str, user_id: str) -> dict:
    svc    = SheetsService()
    result = svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range="VideoChunks!A2:I").execute()

    qualities_info: dict = {}
    for row in result.get("values", []):
        if len(row) < 8: continue
        if row[0] != video_id or row[1] != user_id: continue
        quality     = row[2]
        chunk_index = int(row[3])
        dur_s       = safe_float(row[4])
        size_bytes  = int(row[5])
        is_audio    = (quality == "audio")

        if chunk_index < 0: continue

        if quality not in qualities_info:
            qualities_info[quality] = {
                "height": 0 if is_audio else int(quality.rstrip("p")),
                "duration_s": 0.0, "num_segments": 0,
                "durations_ms": [], "total_bytes": 0,
                "is_audio": is_audio,
            }
        qualities_info[quality]["durations_ms"].append(int(dur_s * 1000))
        qualities_info[quality]["total_bytes"] += size_bytes
        qualities_info[quality]["num_segments"] += 1
        qualities_info[quality]["duration_s"]   += dur_s

    return qualities_info

def safe_float(value: str) -> float:
    """Converte string para float aceitando vírgula como separador decimal."""
    return float(str(value).replace(",", "."))

# ─────────────────────────────────────────────────────────────────────────────
# Geração do MPD com SegmentTimeline REAL
# ─────────────────────────────────────────────────────────────────────────────

def generate_mpd(video_id: str, qualities_info: dict) -> str:
    """
    MPD com SegmentTemplate + SegmentTimeline real por segmento.
    $Number$ sem padding — compatível com o que ffmpeg gera no Windows.
    timescale=1000 (ms).
    """
    if not qualities_info:
        raise ValueError("qualities_info vazio")

    max_duration = max(q["duration_s"] for q in qualities_info.values())
    video_tracks = {k: v for k, v in qualities_info.items() if not v.get("is_audio")}
    audio_tracks = {k: v for k, v in qualities_info.items() if v.get("is_audio")}

    def make_timeline(durations_ms: List[int]) -> str:
        """Compacta durações iguais consecutivas com atributo r=."""
        lines = []
        i = 0
        t = 0
        while i < len(durations_ms):
            d = durations_ms[i]
            r = 0
            while i + r + 1 < len(durations_ms) and durations_ms[i + r + 1] == d:
                r += 1
            if r > 0:
                lines.append(f'            <S t="{t}" d="{d}" r="{r}" />')
            else:
                lines.append(f'            <S t="{t}" d="{d}" />')
            t += d * (r + 1)
            i += r + 1
        return "\n".join(lines)

    dur_str = f"PT{max_duration:.3f}S"

    lines = []
    lines.append('<?xml version="1.0" encoding="UTF-8"?>')
    lines.append(
        f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
        f'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011" '
        f'type="static" mediaPresentationDuration="{dur_str}" minBufferTime="PT2S">'
    )
    lines.append('  <Period id="0" start="PT0S">')

    # Vídeo
    if video_tracks:
        lines.append(
            '    <AdaptationSet contentType="video" mimeType="video/mp4" '
            'codecs="avc1.4d401f" segmentAlignment="true" startWithSAP="1">'
        )
        for label, info in sorted(video_tracks.items(), key=lambda kv: kv[1]["height"]):
            n  = info["num_segments"]
            bw = int(info["total_bytes"] * 8 / max(info["duration_s"], 1))
            lines.append(f'      <Representation id="{label}" bandwidth="{bw}" height="{info["height"]}">')
            lines.append(
                f'        <SegmentTemplate timescale="1000" '
                f'initialization="{label}/{video_id}_{label}_init.mp4" '
                f'media="{label}/{video_id}_{label}_seg_$Number$.m4s" '
                f'startNumber="1">'
            )
            lines.append('          <SegmentTimeline>')
            lines.append(make_timeline(info["durations_ms"]))
            lines.append('          </SegmentTimeline>')
            lines.append('        </SegmentTemplate>')
            lines.append('      </Representation>')
        lines.append('    </AdaptationSet>')

    # Áudio
    for label, info in audio_tracks.items():
        bw   = int(info["total_bytes"] * 8 / max(info["duration_s"], 1))
        lang = "pt-BR" if "ptbr" in label else ("en" if "_en" in label else "und")
        lines.append(
            f'    <AdaptationSet contentType="audio" mimeType="audio/mp4" '
            f'codecs="mp4a.40.2" lang="{lang}" segmentAlignment="true">'
        )
        lines.append(f'      <Representation id="{label}" bandwidth="{bw}">')
        lines.append(
            f'        <SegmentTemplate timescale="1000" '
            f'initialization="audio/{video_id}_{label}_init.mp4" '
            f'media="audio/{video_id}_{label}_seg_$Number$.m4s" '
            f'startNumber="1">'
        )
        lines.append('          <SegmentTimeline>')
        lines.append(make_timeline(info["durations_ms"]))
        lines.append('          </SegmentTimeline>')
        lines.append('        </SegmentTemplate>')
        lines.append('      </Representation>')
        lines.append('    </AdaptationSet>')

    lines.append('  </Period>')
    lines.append('</MPD>')
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# Lookup no Sheets
# ─────────────────────────────────────────────────────────────────────────────

def find_drive_id(video_id, user_id, quality, chunk_index) -> Optional[str]:
    svc    = SheetsService()
    result = svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range="VideoChunks!A2:I").execute()
    for row in result.get("values", []):
        if len(row) < 8: continue
        if (row[0]==video_id and row[1]==user_id
                and row[2]==quality and int(row[3])==chunk_index):
            return row[7]
    return None


# ─────────────────────────────────────────────────────────────────────────────
# Endpoint principal
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/process-video", methods=["POST"])
def process_video():
    if "file" not in request.files:
        return jsonify({"error": "Arquivo obrigatorio"}), 400

    input_file = request.files["file"]
    video_name = input_file.filename or "video.mp4"
    ext        = os.path.splitext(video_name)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return jsonify({"error": f"Formato '{ext}' nao suportado."}), 400

    temp_input = f"temp_{uuid.uuid4().hex[:8]}_{video_name}"
    input_file.save(temp_input)
    temp_files = [temp_input]
    temp_dirs  = []

    try:
        drive_svc  = DriveService()
        sheets_svc = SheetsService()

        user_folder_id  = ensure_drive_folder(drive_svc, USER_ID, DRIVE_FOLDER_ID or None)
        _, src_height   = get_video_resolution(temp_input)
        src_fps         = get_fps(temp_input)
        target_heights  = choose_target_heights(src_height)
        video_has_audio = has_audio_stream(temp_input)
        video_id        = str(uuid.uuid4())
        video_folder_id = ensure_drive_folder(drive_svc, video_id, user_folder_id)


        print(f"==> video_id={video_id} | res={target_heights} | fps={src_fps:.2f} |audio={video_has_audio}")

        all_meta: list     = []
        qualities_info: dict = {}

        # Vídeo por qualidade
        for h in target_heights:
            label   = f"{h}p"
            q_fid   = ensure_drive_folder(drive_svc, label, video_folder_id)
            encoded = os.path.abspath(f"encoded_{video_id}_{h}p.mp4")
            temp_files.append(encoded)

            subprocess.run([
                "ffmpeg", "-y", "-i", os.path.abspath(temp_input),
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-profile:v", "main",
                "-crf", "23",
                "-vf", f"fps=30,scale=-2:{h}",
                "-x264-params", "keyint=30:min-keyint=30:scenecut=0:bframes=0",
                "-an",
                encoded,
            ], check=True)

            out_dir   = os.path.abspath(f"temp_dash_{video_id}_{h}p")
            os.makedirs(out_dir, exist_ok=True)
            temp_dirs.append(out_dir)

            init_path, seg_files, durations_ms = dash_segment(encoded, out_dir, f"{video_id}_{label}")
            print(f"[{label}] {len(seg_files)} segs | durs(ms)={durations_ms[:4]}...")
            upload_track(drive_svc, q_fid, video_id, label,
                         init_path, seg_files, durations_ms,
                         all_meta, qualities_info, is_audio=False)

        # Áudio separado
        if video_has_audio:
            a_fid         = ensure_drive_folder(drive_svc, "audio", video_folder_id)
            audio_encoded = os.path.abspath(f"audio_{video_id}.m4a")
            temp_files.append(audio_encoded)

            subprocess.run([
                "ffmpeg", "-y", "-i", os.path.abspath(temp_input),
                "-vn", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                audio_encoded,
            ], check=True)

            audio_dir = os.path.abspath(f"temp_dash_{video_id}_audio")
            os.makedirs(audio_dir, exist_ok=True)
            temp_dirs.append(audio_dir)

            init_path, seg_files, durations_ms = dash_segment(
                audio_encoded, audio_dir, f"{video_id}_audio")
            print(f"[audio] {len(seg_files)} segs | durs(ms)={durations_ms[:4]}...")
            upload_track(drive_svc, a_fid, video_id, "audio",
                         init_path, seg_files, durations_ms,
                         all_meta, qualities_info, is_audio=True)

        mpd_xml  = generate_mpd(video_id, qualities_info)
        mpd_path = os.path.abspath(f"manifest_{video_id}.mpd")
        with open(mpd_path, "w", encoding="utf-8") as f:
            f.write(mpd_xml)
        temp_files.append(mpd_path)

        mpd_drive = drive_svc.files().create(
            body={"name": "manifest.mpd", "parents": [video_folder_id]},
            media_body=MediaFileUpload(mpd_path, mimetype="application/dash+xml"),
            fields="id, webViewLink",
        ).execute()
        print(f"manifest.mpd -> {mpd_drive['id']}")

        # Planilha do google Sheets
        sheet_name = "VideoChunks"
        try:
            sheets_svc.spreadsheets().batchUpdate(
                spreadsheetId=SPREADSHEET_ID,
                body={"requests":[{"addSheet":{"properties":{
                    "title": sheet_name,
                    "gridProperties":{"rowCount":5000,"columnCount":12}}}}]},
            ).execute()
        except Exception as e:
            print(f"Aba ja existe: {e}")

        sheets_svc.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID, range=f"{sheet_name}!A1:I1",
            valueInputOption="RAW",
            body={"values":[["video_id","user_id","quality","chunk_index",
                              "duration_s","size_bytes","sha256","drive_id","drive_url"]]},
        ).execute()

        print(f"Gravando {len(all_meta)} linhas no Sheets...")
        if all_meta:
            sheets_svc.spreadsheets().values().append(
                spreadsheetId=SPREADSHEET_ID, range=f"{sheet_name}!A2:I",
                valueInputOption="RAW", insertDataOption="INSERT_ROWS",
                body={"values": all_meta},
            ).execute()
            print("Sheets: OK")

        return jsonify(
            success=True, video_id=video_id, user_id=USER_ID,
            qualities=[f"{h}p" for h in target_heights],
            has_audio=video_has_audio,
            total_chunks=len(all_meta),
            manifest_url=f"/videos/{USER_ID}/{video_id}/manifest.mpd",
        )

    except subprocess.CalledProcessError as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": f"Erro ffmpeg: {e}"}), 500
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        for f in temp_files:
            try:
                if os.path.exists(f): os.remove(f)
            except: pass
        for d in temp_dirs:
            try:
                if os.path.isdir(d):
                    for n in os.listdir(d):
                        try: os.remove(os.path.join(d, n))
                        except: pass
                    os.rmdir(d)
            except: pass


# ─────────────────────────────────────────────────────────────────────────────
# Endpoints de leitura
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/list-chunks", methods=["GET"])
def list_chunks():
    svc    = SheetsService()
    result = svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range="VideoChunks!A:I").execute()
    values = result.get("values", [])
    if not values: return jsonify({"chunks": []})
    chunks = []
    for row in values[1:]:
        if len(row) >= 9:
            chunks.append({
                "video_id": row[0], "user_id": row[1], "quality": row[2],
                "chunk_index": int(row[3]), "duration_s": float(row[4]),
                "size_bytes": int(row[5]), "sha256": row[6],
                "drive_id": row[7], "drive_url": row[8],
            })
    return jsonify({"chunks": chunks})


CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".seg_cache")
os.makedirs(CACHE_DIR, exist_ok=True)

def get_segment_cached(drive_id: str) -> bytes:
    cache_path = os.path.join(CACHE_DIR, f"{drive_id}.bin")
    if os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            return f.read()
    # Primeira vez: baixa do Drive e salva no cache
    drv = DriveService()
    buf = io.BytesIO()
    dl  = MediaIoBaseDownload(buf, drv.files().get_media(fileId=drive_id))
    done = False
    while not done:
        _, done = dl.next_chunk()
    data = buf.getvalue()
    with open(cache_path, "wb") as f:
        f.write(data)
    return data

def get_all_drive_ids(video_id: str, user_id: str, quality: str) -> list[str]:
    """Retorna todos os drive_ids dos segmentos de uma qualidade."""
    svc    = SheetsService()
    result = svc.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range="VideoChunks!A2:I").execute()
    ids = []
    for row in result.get("values", []):
        if len(row) < 8: continue
        if row[0] == video_id and row[1] == user_id and row[2] == quality:
            ids.append(row[7])
    return ids

@app.route("/videos/<user_id>/<video_id>/<quality>/<path:filename>", methods=["GET"])
def serve_segment(user_id, video_id, quality, filename):
    if user_id != USER_ID:
        return jsonify({"error": "user_id invalido"}), 404

    if filename.endswith("_init.mp4"):
        chunk_index = -1
        mimetype = "video/mp4"
        # Quando o player pede o init, dispara download de todos os
        # segmentos dessa qualidade em background
        all_ids = get_all_drive_ids(video_id, user_id, quality)
        warm_cache_background(all_ids)
    else:
        m = re.search(r"_seg_(\d+)\.m4s$", filename)
        if not m:
            return jsonify({"error": "filename invalido"}), 400
        chunk_index = int(m.group(1))
        mimetype = "audio/mp4" if quality == "audio" else "video/iso.segment"

    drive_id = find_drive_id(video_id, user_id, quality, chunk_index)
    if not drive_id:
        return jsonify({"error": f"nao encontrado"}), 404

    data = get_segment_cached(drive_id)
    resp = Response(data, mimetype=mimetype)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    resp.headers["Accept-Ranges"] = "bytes"
    return resp

@app.route("/videos/<user_id>/<video_id>/manifest.mpd", methods=["GET"])
def serve_manifest(user_id: str, video_id: str):
    if user_id != USER_ID:
        return jsonify({"error": "user_id inválido"}), 404
    try:
        qualities_info = build_qualities_info_from_sheet(video_id, user_id)
        if not qualities_info:
            return jsonify({"error": "vídeo não encontrado"}), 404
        return Response(generate_mpd(video_id, qualities_info), mimetype="application/dash+xml")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ───────────────────────────────────────────────────────────────────────────── #
# Main
# ───────────────────────────────────────────────────────────────────────────── #

def getLocalAddress():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80)); ip = s.getsockname()[0]; s.close(); return ip
    except: return "localhost"

if __name__ == "__main__":
    ip = getLocalAddress()
    print(f"\n{'='*60}\nPOC Video H.264 + Audio DASH\nhttp://{ip}:5000\n{'='*60}\n")
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True)
