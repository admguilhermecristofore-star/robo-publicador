"""Publicação de Reels no Instagram — API oficial (Graph API com token de usuário do sistema).

Token: usuário do sistema "Publicador Reels" no portfólio Guilherme Cristofore (não expira).

Fluxo oficial para vídeo local (upload resumível, sem precisar de link público):
  1. cria o contêiner do Reel  (POST /{ig-id}/media, upload_type=resumable)
  2. envia o arquivo           (POST rupload.facebook.com/ig-api-upload/...)
  3. espera o processamento    (status_code = FINISHED)
  4. publica                   (POST /{ig-id}/media_publish)

O Instagram NÃO permite programar pela API: o robô publica no horário da Data Postar.
Limite da Meta: 50 publicações por conta a cada 24h (usamos bem menos).
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

import config

log = logging.getLogger(__name__)

API = f"https://graph.facebook.com/{config.META_API_VERSION}"
RUPLOAD = f"https://rupload.facebook.com/ig-api-upload/{config.META_API_VERSION}"
LIMITE_LEGENDA = 2200
ARQUIVO_TOKENS = config.BASE_DIR / "meta_tokens.json"  # tokens renovados ficam aqui (fora do Git)


class ErroInstagram(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Contas e tokens
# ---------------------------------------------------------------------------
def contas_configuradas() -> dict[str, dict]:
    """{'instagram': {...perfil 1}, 'instagram2': {...perfil 2}} conforme o .env."""
    contas = {}
    for rede, n in (("instagram", "1"), ("instagram2", "2")):
        ig_id = getattr(config, f"INSTAGRAM_ID_{n}")
        token = getattr(config, f"META_TOKEN_{n}") or config.META_TOKEN
        if ig_id and token:
            contas[rede] = {"rede": rede, "ig_id": ig_id, "token_env": token}
    return contas


def _ler_tokens() -> dict:
    try:
        return json.loads(ARQUIVO_TOKENS.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _salvar_token(ig_id: str, token: str) -> None:
    dados = _ler_tokens()
    dados[ig_id] = {"token": token, "renovado_em": datetime.now().isoformat(timespec="seconds")}
    ARQUIVO_TOKENS.write_text(json.dumps(dados, indent=2), encoding="utf-8")


def token_atual(conta: dict) -> str:
    """Token de usuário do sistema: não expira, não precisa renovar."""
    return conta["token_env"]


def _checar(resposta: requests.Response) -> dict:
    try:
        dados = resposta.json()
    except ValueError:
        raise ErroInstagram(f"HTTP {resposta.status_code}: {resposta.text[:300]}")
    if resposta.status_code >= 400 or "error" in dados:
        erro = dados.get("error", dados)
        raise ErroInstagram(f"{erro.get('message', erro)} (código {erro.get('code')}/{erro.get('error_subcode')})")
    return dados


def info_conta(conta: dict) -> dict:
    token = token_atual(conta)
    return _checar(requests.get(f"{API}/{conta['ig_id']}", params={
        "fields": "id,username,name,followers_count,media_count", "access_token": token}, timeout=30))


def descobrir_contas(token: str, business_id: str) -> list[dict]:
    """Lista os perfis do Instagram que o token enxerga (para preencher INSTAGRAM_ID_1/2)."""
    achados = {}
    tentativas = [
        (f"{API}/me/accounts", {"fields": "name,instagram_business_account{id,username}"}),
        (f"{API}/{business_id}/owned_instagram_accounts", {"fields": "id,username"}),
        (f"{API}/{business_id}/instagram_business_accounts", {"fields": "id,username"}),
        (f"{API}/{business_id}/instagram_accounts", {"fields": "id,username"}),
        (f"{API}/{business_id}/owned_pages", {"fields": "name,instagram_business_account{id,username}"}),
    ]
    try:
        eu = _checar(requests.get(f"{API}/me", params={"fields": "id,name", "access_token": token}, timeout=30))
        print(f"  token OK — usuário: {eu.get('name')} ({eu.get('id')})")
        perms = _checar(requests.get(f"{API}/me/permissions", params={"access_token": token}, timeout=30))
        print("  permissões:", ", ".join(p["permission"] for p in perms.get("data", []) if p.get("status") == "granted"))
    except (ErroInstagram, requests.RequestException) as e:
        print(f"  token com problema: {e}")
    for url, params in tentativas:
        rota = url.replace(API, "")
        try:
            dados = _checar(requests.get(url, params={**params, "access_token": token}, timeout=30))
            print(f"  {rota}: {len(dados.get('data', []))} item(ns)")
        except (ErroInstagram, requests.RequestException) as e:
            print(f"  {rota}: erro — {e}")
            continue
        for item in dados.get("data", []):
            ig = item.get("instagram_business_account") or item
            if ig.get("id") and ig.get("username"):
                achados[ig["id"]] = ig["username"]
    return [{"id": k, "username": v} for k, v in achados.items()]


# ---------------------------------------------------------------------------
# Publicação
# ---------------------------------------------------------------------------
def criar_container_trial(video_url: str, legenda: str, conta: dict, compartilhar_no_feed: bool = True,
                          espera_max_s: int = 1500, trial: bool = True,
                          colaboradores: list[str] | None = None) -> str:
    """Cria (sem publicar) o contêiner do Reel (trial ou normal) a partir de um link público e espera processar."""
    if not video_url:
        raise ErroInstagram("Envio por link precisa do vídeo em link público (video_url)")
    token = token_atual(conta)
    dados = {"media_type": "REELS", "video_url": video_url, "caption": (legenda or "").strip()[:LIMITE_LEGENDA],
             "share_to_feed": "true" if compartilhar_no_feed else "false", "access_token": token}
    if colaboradores:  # collab: o convite vai para esses perfis, que precisam aceitar no app
        dados["collaborators"] = json.dumps(colaboradores)
    if trial:
        dados["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
    container = _checar(requests.post(f"{API}/{conta['ig_id']}/media", data=dados, timeout=120))["id"]
    log.info("Instagram (%s): contêiner %s%s criado por link, processando...", conta["rede"],
             "TRIAL " if trial else "", container)
    _esperar(container, token, espera_max_s)
    return container


def _publicar_trial(video_url, legenda, conta, compartilhar_no_feed, espera_max_s, trial: bool = True,
                    colaboradores: list[str] | None = None) -> str:
    token = token_atual(conta)
    container = criar_container_trial(video_url, legenda, conta, compartilhar_no_feed, espera_max_s, trial=trial,
                                      colaboradores=colaboradores)
    media_id = _checar(requests.post(f"{API}/{conta['ig_id']}/media_publish", data={
        "creation_id": container, "access_token": token}, timeout=60))["id"]
    try:
        info = _checar(requests.get(f"{API}/{media_id}", params={
            "fields": "permalink,is_shared_to_feed,media_product_type", "access_token": token}, timeout=30))
    except ErroInstagram:
        info = {}
    log.info("Instagram OK por link (%s): %s %s", conta["rede"], info.get("permalink") or media_id,
             {k: v for k, v in info.items() if k != "permalink" and k != "id"})
    return media_id


def publicar_reel(video: Path, legenda: str, conta: dict, compartilhar_no_feed: bool = True,
                  espera_max_s: int = 1500, trial: bool = False, video_url: str | None = None,
                  colaboradores: list[str] | None = None) -> str:
    """Publica o Reel e devolve o ID da publicação.

    trial=True: publica como trial reel (só não seguidores). A liberação para os
    seguidores é manual no app (a API da Meta ainda não permite).
    """
    token = token_atual(conta)
    ig_id = conta["ig_id"]
    legenda = (legenda or "").strip()[:LIMITE_LEGENDA]

    if trial:
        # 24/11/2026: com envio por arquivo (resumable) o Instagram ignorou o trial_params e
        # publicou como Reel normal. Trial só vai por link público (video_url).
        return _publicar_trial(video_url, legenda, conta, compartilhar_no_feed, espera_max_s)
    if video_url:  # vídeo grande: por link é mais confiável que o envio direto do arquivo
        return _publicar_trial(video_url, legenda, conta, compartilhar_no_feed, espera_max_s, trial=False,
                               colaboradores=colaboradores)

    # 1. contêiner
    campos = {
        "media_type": "REELS", "upload_type": "resumable", "caption": legenda,
        "share_to_feed": "true" if compartilhar_no_feed else "false", "access_token": token,
    }
    if colaboradores:
        campos["collaborators"] = json.dumps(colaboradores)
    if trial:
        campos["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
    dados = _checar(requests.post(f"{API}/{ig_id}/media", data=campos, timeout=60))
    container = dados["id"]
    log.info("Instagram (%s): contêiner %s criado, enviando vídeo...", conta["rede"], container)

    # 2. upload do arquivo
    tamanho = video.stat().st_size
    with open(video, "rb") as f:
        r = requests.post(f"{RUPLOAD}/{container}", data=f, timeout=600, headers={
            "Authorization": f"OAuth {token}", "offset": "0", "file_size": str(tamanho)})
    try:
        resultado = _checar(r)
        if not resultado.get("success", True):
            log.warning("Instagram (%s): upload respondeu %s — conferindo o processamento", conta["rede"], resultado)
    except ErroInstagram as e:
        # Na prática o rupload às vezes responde ProcessingFailedError mesmo tendo recebido o
        # vídeo inteiro (testado em 24/11/2026: o contêiner terminou como FINISHED).
        # Quem decide é o status do contêiner, conferido logo abaixo.
        log.warning("Instagram (%s): upload respondeu erro (%s) — conferindo o processamento", conta["rede"], e)

    # 3. aguarda processamento
    inicio = time.time()
    while True:
        st = _checar(requests.get(f"{API}/{container}", params={
            "fields": "status_code,status", "access_token": token}, timeout=30))
        codigo = st.get("status_code")
        if codigo == "FINISHED":
            break
        if codigo in ("ERROR", "EXPIRED"):
            raise ErroInstagram(f"Instagram recusou o vídeo: {st.get('status')}")
        if time.time() - inicio > espera_max_s:
            raise ErroInstagram("Tempo esgotado esperando o Instagram processar o vídeo")
        time.sleep(10)

    # 4. publica
    pub = _checar(requests.post(f"{API}/{ig_id}/media_publish", data={
        "creation_id": container, "access_token": token}, timeout=60))
    media_id = pub["id"]
    try:
        link = _checar(requests.get(f"{API}/{media_id}", params={
            "fields": "permalink", "access_token": token}, timeout=30)).get("permalink")
    except ErroInstagram:
        link = None
    log.info("Instagram OK (%s): %s", conta["rede"], link or media_id)
    return media_id


def _esperar(container: str, token: str, espera_max_s: int = 300) -> None:
    inicio = time.time()
    while True:
        st = _checar(requests.get(f"{API}/{container}", params={
            "fields": "status_code,status", "access_token": token}, timeout=30))
        if st.get("status_code") in (None, "FINISHED"):
            return
        if st.get("status_code") in ("ERROR", "EXPIRED"):
            raise ErroInstagram(f"Instagram recusou a mídia: {st.get('status')}")
        if time.time() - inicio > espera_max_s:
            raise ErroInstagram("Tempo esgotado esperando o Instagram processar a mídia")
        time.sleep(5)


def publicar_imagens(urls: list[str], legenda: str, conta: dict,
                     colaboradores: list[str] | None = None) -> str:
    """Estático (1 imagem) ou carrossel (2 a 10). As imagens precisam estar em link público (JPEG)."""
    if not urls:
        raise ErroInstagram("Nenhuma imagem para publicar")
    if len(urls) > 10:
        raise ErroInstagram(f"Carrossel com {len(urls)} imagens: o Instagram aceita no máximo 10")
    token = token_atual(conta)
    ig_id = conta["ig_id"]
    legenda = (legenda or "").strip()[:LIMITE_LEGENDA]

    extra = {"collaborators": json.dumps(colaboradores)} if colaboradores else {}
    if len(urls) == 1:
        container = _checar(requests.post(f"{API}/{ig_id}/media", data={
            "image_url": urls[0], "caption": legenda, "access_token": token, **extra}, timeout=120))["id"]
    else:
        filhos = []
        for url in urls:
            filho = _checar(requests.post(f"{API}/{ig_id}/media", data={
                "image_url": url, "is_carousel_item": "true", "access_token": token}, timeout=120))["id"]
            filhos.append(filho)
        for filho in filhos:
            _esperar(filho, token)
        container = _checar(requests.post(f"{API}/{ig_id}/media", data={
            "media_type": "CAROUSEL", "children": ",".join(filhos), "caption": legenda,
            "access_token": token, **extra}, timeout=120))["id"]
    log.info("Instagram (%s): contêiner %s com %s imagem(ns)", conta["rede"], container, len(urls))
    _esperar(container, token)

    media_id = _checar(requests.post(f"{API}/{ig_id}/media_publish", data={
        "creation_id": container, "access_token": token}, timeout=60))["id"]
    try:
        link = _checar(requests.get(f"{API}/{media_id}", params={
            "fields": "permalink", "access_token": token}, timeout=30)).get("permalink")
    except ErroInstagram:
        link = None
    log.info("Instagram OK (%s): %s", conta["rede"], link or media_id)
    return media_id


# ---------------------------------------------------------------------------
# Métricas (precisa da permissão instagram_manage_insights no token)
# ---------------------------------------------------------------------------
METRICAS_REEL = ["views", "reach", "shares", "saved", "likes", "comments", "ig_reels_avg_watch_time"]


def metricas_reel(media_id: str, conta: dict) -> dict:
    """{'views':..,'reach':..,'shares':..,'saved':..,'likes':..,'comments':..,'tempo_medio_s':..,'permalink':..}

    Pede tudo de uma vez; se a Meta recusar alguma métrica, tenta uma a uma e
    devolve as que vierem (as que faltarem ficam None).
    """
    token = token_atual(conta)

    def _pedir(metricas):
        dados = _checar(requests.get(f"{API}/{media_id}/insights", params={
            "metric": ",".join(metricas), "access_token": token}, timeout=30))
        out = {}
        for m in dados.get("data", []):
            valores = m.get("values") or [{}]
            out[m["name"]] = m.get("total_value", {}).get("value", valores[0].get("value"))
        return out

    try:
        brutos = _pedir(METRICAS_REEL)
    except ErroInstagram as e:
        if "permission" in str(e).lower() or "(código 10/" in str(e) or "(código 200/" in str(e):
            raise
        brutos = {}
        for m in METRICAS_REEL:
            try:
                brutos.update(_pedir([m]))
            except ErroInstagram as e2:
                log.debug("Métrica %s indisponível para %s: %s", m, media_id, e2)

    tempo_ms = brutos.pop("ig_reels_avg_watch_time", None)
    brutos["tempo_medio_s"] = round(tempo_ms / 1000, 1) if isinstance(tempo_ms, (int, float)) else None
    try:
        brutos["permalink"] = _checar(requests.get(f"{API}/{media_id}", params={
            "fields": "permalink", "access_token": token}, timeout=30)).get("permalink")
    except ErroInstagram:
        brutos["permalink"] = None
    return brutos
