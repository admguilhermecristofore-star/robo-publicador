"""Facebook (página ligada ao @guilhermecristoforeofc): o mesmo conteúdo do Instagram principal.

Vídeo -> Reel da página (vídeo maior que 90s ou fora do formato cai para vídeo normal).
Estático -> foto. Carrossel -> post com várias fotos.

Usa o mesmo META_TOKEN do Instagram (usuário do sistema) para pegar o token da página.
O token precisa das permissões pages_manage_posts e pages_read_engagement na página.
"""
from __future__ import annotations

import json
import logging
import time

import requests

import config

log = logging.getLogger(__name__)

API = f"https://graph.facebook.com/{config.META_API_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/video-upload/{config.META_API_VERSION}"

_token_pagina = None


class ErroFacebook(RuntimeError):
    pass


def _ok(resp: requests.Response) -> dict:
    try:
        dados = resp.json()
    except ValueError:
        dados = {}
    if resp.status_code >= 400 or "error" in dados:
        erro = dados.get("error", {}) if isinstance(dados, dict) else {}
        raise ErroFacebook(f"{erro.get('message', resp.text[:300])} (código {erro.get('code')}/{erro.get('error_subcode')})")
    return dados


def _pagina() -> tuple[str, str]:
    """(id da página, token da página)."""
    global _token_pagina
    pagina = config.FACEBOOK_PAGE_ID
    if not pagina:
        raise ErroFacebook("FACEBOOK_PAGE_ID não preenchido")
    if _token_pagina is None:
        token = config.META_TOKEN_1 or config.META_TOKEN
        dados = _ok(requests.get(f"{API}/{pagina}", params={"fields": "name,access_token", "access_token": token}, timeout=30))
        if not dados.get("access_token"):
            raise ErroFacebook("o token não tem acesso de publicação na página (falta pages_manage_posts)")
        _token_pagina = dados["access_token"]
        log.info("Facebook: página '%s' conectada", dados.get("name"))
    return pagina, _token_pagina


def _esperar_video(video_id: str, token: str, limite_s: int = 600) -> None:
    fim = time.time() + limite_s
    while time.time() < fim:
        st = _ok(requests.get(f"{API}/{video_id}", params={"fields": "status", "access_token": token}, timeout=30))
        s = st.get("status", {})
        if s.get("video_status") == "ready" or (s.get("publishing_phase") or {}).get("status") == "complete":
            return
        if s.get("video_status") == "error" or (s.get("processing_phase") or {}).get("status") == "error":
            raise ErroFacebook(f"o Facebook não conseguiu processar o vídeo: {s}")
        time.sleep(10)
    log.warning("Facebook: vídeo %s ainda processando depois de %ss (segue publicado em segundo plano)", video_id, limite_s)


def publicar_video(video_url: str, legenda: str) -> str:
    pagina, token = _pagina()
    try:  # Reel da página
        ini = _ok(requests.post(f"{API}/{pagina}/video_reels",
                                data={"upload_phase": "start", "access_token": token}, timeout=60))
        vid = ini["video_id"]
        _ok(requests.post(f"{RUPLOAD}/{vid}", headers={"Authorization": f"OAuth {token}", "file_url": video_url}, timeout=300))
        _ok(requests.post(f"{API}/{pagina}/video_reels", data={
            "upload_phase": "finish", "video_id": vid, "video_state": "PUBLISHED",
            "description": legenda, "access_token": token}, timeout=60))
        _esperar_video(vid, token)
        log.info("Facebook OK (reel): video %s", vid)
        return str(vid)
    except ErroFacebook as e:
        log.warning("Facebook: não saiu como Reel (%s); publicando como vídeo normal", e)
    dados = _ok(requests.post(f"{API}/{pagina}/videos", data={
        "file_url": video_url, "description": legenda, "access_token": token}, timeout=300))
    log.info("Facebook OK (vídeo): %s", dados.get("id"))
    return str(dados.get("id"))


def publicar_imagens(urls: list[str], legenda: str) -> str:
    pagina, token = _pagina()
    if len(urls) == 1:
        dados = _ok(requests.post(f"{API}/{pagina}/photos", data={
            "url": urls[0], "message": legenda, "access_token": token}, timeout=120))
        log.info("Facebook OK (foto): %s", dados.get("post_id") or dados.get("id"))
        return str(dados.get("post_id") or dados.get("id"))
    ids = []
    for u in urls:
        f = _ok(requests.post(f"{API}/{pagina}/photos", data={
            "url": u, "published": "false", "access_token": token}, timeout=120))
        ids.append({"media_fbid": f["id"]})
    campos = {"message": legenda, "access_token": token}
    for i, m in enumerate(ids):
        campos[f"attached_media[{i}]"] = json.dumps(m)
    dados = _ok(requests.post(f"{API}/{pagina}/feed", data=campos, timeout=120))
    log.info("Facebook OK (álbum com %s fotos): %s", len(ids), dados.get("id"))
    return str(dados.get("id"))
