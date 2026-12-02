"""Carrossel e estático: acha as imagens, deixa num link público e apaga depois.

Na planilha, coluna B (Nome do Arquivo), por exemplo:
  CALENDARIO\\2026-12-01\\12h_carrossel_recomecar (6 imagens)  -> 12h_carrossel_recomecar_01.jpg ... _06.jpg
  CALENDARIO\\2026-12-01\\08h_estatico_conselho.jpg            -> 08h_estatico_conselho.jpg

Onde procura as imagens:
  1. Pasta local CALENDARIO_DIR (no PC: C:\\Users\\Usuario\\Carrossel Forja\\CALENDARIO)
  2. Google Drive: pasta com o nome da data (ex.: 2026-12-01) dentro de qualquer "CALENDARIO"

O Instagram só aceita imagem por LINK público. Na nuvem (GitHub Actions) o robô sobe as
imagens num ramo temporário "midia" do repositório público e apaga depois de publicar.
"""
from __future__ import annotations

import base64
import io
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import requests

import config

log = logging.getLogger(__name__)

EXT = (".jpg", ".jpeg", ".png")
RAMO = "midia"
LIMITE_API = 25 * 1024 * 1024   # acima disso a API de conteúdo do GitHub recusa (422)
LIMITE_GIT = 95 * 1024 * 1024   # o GitHub não aceita arquivo acima de 100 MB


@dataclass
class Referencia:
    data: str | None  # pasta da data, ex.: 2026-12-01
    prefixo: str      # ex.: 12h_carrossel_recomecar


def referencia(nome_arquivo: str) -> Referencia | None:
    partes = [p for p in re.split(r"[\\/]+", (nome_arquivo or "").strip()) if p]
    if not partes:
        return None
    data = next((p for p in partes if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p)), None)
    ultimo = re.sub(r"\s*\(.*?\)\s*$", "", partes[-1]).strip()
    ultimo = re.sub(r"\.(jpe?g|png)$", "", ultimo, flags=re.I)
    return Referencia(data, ultimo) if ultimo else None


def _combina(nome: str, prefixo: str) -> bool:
    base, ext = os.path.splitext(nome)
    if ext.lower() not in EXT:
        return False
    return base.lower() == prefixo.lower() or re.fullmatch(re.escape(prefixo) + r"[_ -]\d{1,2}", base, re.I) is not None


def _ordem(nome: str) -> tuple:
    m = re.search(r"(\d{1,2})$", os.path.splitext(nome)[0])
    return (int(m.group(1)) if m else 0, nome.lower())


# ---------------------------------------------------------------------------
# Onde estão as imagens
# ---------------------------------------------------------------------------
def _locais(ref: Referencia) -> list[Path]:
    raiz = config.CALENDARIO_DIR
    if not raiz or not raiz.exists():
        return []
    pastas = [raiz / ref.data] if ref.data else [p for p in raiz.iterdir() if p.is_dir()]
    for pasta in pastas:
        if pasta.is_dir():
            achadas = sorted((a for a in pasta.iterdir() if a.is_file() and _combina(a.name, ref.prefixo)),
                             key=lambda a: _ordem(a.name))
            if achadas:
                return achadas
    return []


_cache_drive: dict[tuple, list[dict]] = {}


def _no_drive(ref: Referencia) -> list[dict]:
    """[{id, name}] das imagens no Drive, em ordem."""
    chave = (ref.data, ref.prefixo)
    if chave in _cache_drive:
        return _cache_drive[chave]
    from services.drive import _drive
    comuns = dict(supportsAllDrives=True, includeItemsFromAllDrives=True, corpora="allDrives")
    seguro = ref.prefixo.replace("\\", "\\\\").replace("'", "\\'")
    q = f"name contains '{seguro}' and trashed = false and mimeType contains 'image/'"
    if ref.data:
        pastas = _drive().files().list(
            q=f"name = '{ref.data}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            fields="files(id)", pageSize=10, **comuns).execute().get("files", [])
        if not pastas:
            _cache_drive[chave] = []
            return []
        q += " and (" + " or ".join(f"'{p['id']}' in parents" for p in pastas) + ")"
    arquivos = _drive().files().list(q=q, fields="files(id,name,modifiedTime)", pageSize=50,
                                     orderBy="modifiedTime desc", **comuns).execute().get("files", [])
    vistos, achadas = set(), []
    for a in arquivos:  # mais recente primeiro; ignora nome repetido
        if _combina(a["name"], ref.prefixo) and a["name"].lower() not in vistos:
            vistos.add(a["name"].lower())
            achadas.append(a)
    achadas.sort(key=lambda a: _ordem(a["name"]))
    _cache_drive[chave] = achadas
    return achadas


def contar(nome_arquivo: str) -> int:
    """Quantas imagens existem para a linha (0 = não achou)."""
    ref = referencia(nome_arquivo)
    if not ref:
        return 0
    n = len(_locais(ref))
    if n:
        return n
    try:
        return len(_no_drive(ref))
    except Exception as e:
        log.warning("Busca das imagens no Drive falhou: %s", e)
        return 0


def obter(nome_arquivo: str) -> list[tuple[str, bytes]]:
    """[(nome, conteúdo)] das imagens, em ordem."""
    ref = referencia(nome_arquivo)
    if not ref:
        raise FileNotFoundError(f"Nome de imagem inválido: {nome_arquivo!r}")
    locais = _locais(ref)
    if locais:
        log.info("Imagens locais: %s", ", ".join(a.name for a in locais))
        return [(a.name, a.read_bytes()) for a in locais]
    from googleapiclient.http import MediaIoBaseDownload
    from services.drive import _drive
    saida = []
    for a in _no_drive(ref):
        buf = io.BytesIO()
        req = _drive().files().get_media(fileId=a["id"], supportsAllDrives=True)
        down = MediaIoBaseDownload(buf, req)
        feito = False
        while not feito:
            _, feito = down.next_chunk(num_retries=3)
        saida.append((a["name"], buf.getvalue()))
    if not saida:
        raise FileNotFoundError(f"Imagens de '{ref.prefixo}' ({ref.data or 'sem data'}) não achadas "
                                f"na pasta CALENDARIO nem no Google Drive")
    log.info("Imagens do Drive: %s", ", ".join(n for n, _ in saida))
    return saida


# ---------------------------------------------------------------------------
# Link público temporário (ramo "midia" do repositório público, via API do GitHub)
# ---------------------------------------------------------------------------
class Hospedagem:
    def __init__(self):
        self.token = os.getenv("GITHUB_TOKEN")
        self.repo = os.getenv("GITHUB_REPOSITORY") or config.GITHUB_REPO
        if not self.token or not self.repo:
            raise RuntimeError("Carrossel/estático só são publicados pela nuvem (GitHub Actions): "
                               "falta GITHUB_TOKEN para gerar o link público das imagens")
        self.api = f"https://api.github.com/repos/{self.repo}"
        self.h = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}
        self.enviados: list[tuple[str, str]] = []  # (caminho, sha)
        self._garantir_ramo()

    def _garantir_ramo(self):
        if requests.get(f"{self.api}/branches/{RAMO}", headers=self.h, timeout=30).status_code == 200:
            return
        main = requests.get(f"{self.api}/git/ref/heads/main", headers=self.h, timeout=30).json()
        r = requests.post(f"{self.api}/git/refs", headers=self.h, timeout=30,
                          json={"ref": f"refs/heads/{RAMO}", "sha": main["object"]["sha"]})
        if r.status_code not in (201, 422):
            raise RuntimeError(f"Não consegui criar o ramo {RAMO}: {r.status_code} {r.text[:200]}")

    def enviar(self, nome: str, conteudo: bytes) -> str:
        seguro = re.sub(r"[^A-Za-z0-9._-]+", "_", nome)
        caminho = f"tmp/{uuid.uuid4().hex[:12]}/{seguro}"
        if len(conteudo) > LIMITE_API:  # API do GitHub recusa arquivos grandes: vai por git push
            return self._enviar_git(caminho, conteudo)
        r = requests.put(f"{self.api}/contents/{caminho}", headers=self.h, timeout=60, json={
            "message": f"imagem temporária {seguro}", "branch": RAMO,
            "content": base64.b64encode(conteudo).decode()})
        if r.status_code not in (200, 201):
            raise RuntimeError(f"Falha ao subir {nome}: {r.status_code} {r.text[:200]}")
        self.enviados.append((caminho, r.json()["content"]["sha"]))
        url = f"https://raw.githubusercontent.com/{self.repo}/{RAMO}/{caminho}"
        for _ in range(12):  # espera o link responder
            if requests.head(url, timeout=20).status_code == 200:
                break
            time.sleep(5)
        return url

    def _url(self, caminho: str) -> str:
        url = f"https://raw.githubusercontent.com/{self.repo}/{RAMO}/{caminho}"
        for _ in range(12):  # espera o link responder
            if requests.head(url, timeout=30).status_code == 200:
                break
            time.sleep(5)
        return url

    def _enviar_git(self, caminho: str, conteudo: bytes) -> str:
        import subprocess
        import tempfile
        if len(conteudo) > LIMITE_GIT:
            raise RuntimeError(f"Vídeo com {len(conteudo) / 1048576:.0f} MB: o limite é 95 MB. Comprima o vídeo.")
        with tempfile.TemporaryDirectory() as pasta:
            destino = Path(pasta) / caminho
            destino.parent.mkdir(parents=True)
            destino.write_bytes(conteudo)
            remoto = f"https://x-access-token:{self.token}@github.com/{self.repo}.git"
            for cmd in (["git", "init", "-q", "-b", RAMO],
                        ["git", "-c", "user.name=robo", "-c", "user.email=robo@users.noreply.github.com",
                         "add", "."],
                        ["git", "-c", "user.name=robo", "-c", "user.email=robo@users.noreply.github.com",
                         "commit", "-q", "-m", "vídeo temporário"],
                        ["git", "push", "-q", "--force", remoto, RAMO]):
                r = subprocess.run(cmd, cwd=pasta, capture_output=True, text=True)
                if r.returncode:
                    erro = (r.stderr or r.stdout).replace(self.token, "***")[:300]
                    raise RuntimeError(f"Falha ao subir o vídeo por git: {erro}")
        self.via_git = True
        log.info("Vídeo grande (%.0f MB) enviado por git para o link temporário", len(conteudo) / 1048576)
        return self._url(caminho)

    def apagar(self):
        if getattr(self, "via_git", False):  # troca o ramo por um vazio (apaga o vídeo)
            import subprocess
            import tempfile
            with tempfile.TemporaryDirectory() as pasta:
                remoto = f"https://x-access-token:{self.token}@github.com/{self.repo}.git"
                for cmd in (["git", "init", "-q", "-b", RAMO],
                            ["git", "-c", "user.name=robo", "-c", "user.email=robo@users.noreply.github.com",
                             "commit", "-q", "--allow-empty", "-m", "limpa mídia temporária"],
                            ["git", "push", "-q", "--force", remoto, RAMO]):
                    subprocess.run(cmd, cwd=pasta, capture_output=True, text=True)
            self.via_git = False
        for caminho, sha in self.enviados:
            try:
                requests.delete(f"{self.api}/contents/{caminho}", headers=self.h, timeout=60, json={
                    "message": "remove imagem temporária", "sha": sha, "branch": RAMO})
            except requests.RequestException as e:
                log.warning("Não apaguei %s: %s", caminho, e)
        self.enviados.clear()
