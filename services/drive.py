"""Download dos vídeos do Google Drive para a pasta temp/."""
from __future__ import annotations

import io
import logging
import re
from pathlib import Path

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

import config
from services.google_auth import obter_credenciais

log = logging.getLogger(__name__)

_servico = None


def _drive():
    global _servico
    if _servico is None:
        _servico = build("drive", "v3", credentials=obter_credenciais(), cache_discovery=False)
    return _servico


def _resetar():
    global _servico
    _servico = None


def obter_info(file_id: str) -> dict:
    """Nome, tipo e tamanho do arquivo (também confirma que o robô tem acesso).

    Reconecta se a conexão caiu (BrokenPipe depois de longas esperas no Instagram).
    """
    for tentativa in range(3):
        try:
            return _drive().files().get(
                fileId=file_id, fields="id,name,mimeType,size", supportsAllDrives=True
            ).execute()
        except (BrokenPipeError, ConnectionError, OSError) as e:
            if tentativa == 2:
                raise
            log.warning("Conexão com o Drive caiu (%s); reconectando", e)
            _resetar()


_cache_nomes: dict[str, str | None] = {}


def buscar_por_nome(*nomes: str) -> str | None:
    """Acha o vídeo no Drive pelo nome do arquivo (o mais recente, se houver repetidos).

    Tenta cada nome na ordem; aceita com ou sem extensão (.mp4/.mov).
    """
    candidatos = []
    for n in nomes:
        n = (n or "").strip()
        if not n or n.lower().startswith("http"):
            continue
        candidatos.append(n)
        if "." not in n[-5:]:
            candidatos += [n + ".mp4", n + ".mov"]
    for nome in candidatos:
        if nome in _cache_nomes:
            if _cache_nomes[nome]:
                return _cache_nomes[nome]
            continue
        seguro = nome.replace("\\", "\\\\").replace("'", "\\'")
        resp = _drive().files().list(
            q=f"name = '{seguro}' and trashed = false and mimeType contains 'video/'",
            fields="files(id,name,modifiedTime)", orderBy="modifiedTime desc", pageSize=5,
            supportsAllDrives=True, includeItemsFromAllDrives=True, corpora="allDrives",
        ).execute()
        arquivos = resp.get("files", [])
        _cache_nomes[nome] = arquivos[0]["id"] if arquivos else None
        if arquivos:
            if len(arquivos) > 1:
                log.warning("Mais de um vídeo no Drive com o nome '%s'; usando o mais recente", nome)
            log.info("Vídeo achado no Drive pelo nome: %s", nome)
            return arquivos[0]["id"]
    return None


def baixar_video(file_id: str, destino: Path | None = None) -> Path:
    """Baixa o arquivo do Drive e devolve o caminho local."""
    destino = destino or config.TEMP_DIR
    info = obter_info(file_id)
    if not info.get("mimeType", "").startswith("video/"):
        raise ValueError(f"Arquivo do Drive não é vídeo: {info.get('name')} ({info.get('mimeType')})")

    nome_seguro = re.sub(r'[\\/:*?"<>|]+', "_", info["name"])
    caminho = destino / f"{file_id[:8]}_{nome_seguro}"
    tamanho_mb = int(info.get("size", 0)) / 1_048_576
    log.info("Baixando '%s' (%.1f MB)...", info["name"], tamanho_mb)

    _resetar()  # conexão nova para o download
    request = _drive().files().get_media(fileId=file_id, supportsAllDrives=True)
    with io.FileIO(caminho, "wb") as arquivo:
        downloader = MediaIoBaseDownload(arquivo, request, chunksize=10 * 1024 * 1024)
        concluido = False
        while not concluido:
            _, concluido = downloader.next_chunk(num_retries=3)

    log.info("Download concluído: %s", caminho.name)
    return caminho


def apagar_temporario(caminho: Path | None) -> None:
    if caminho and caminho.exists():
        try:
            caminho.unlink()
        except OSError as e:
            log.warning("Não foi possível apagar %s: %s", caminho, e)
