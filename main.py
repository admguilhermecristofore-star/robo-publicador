"""Orquestrador do robô.

Comandos (na pasta do projeto, com o venv ativo):
  python -m services.sheets                     -> mostra a fila e o que falta em cada linha
  python main.py canal                          -> mostra o canal do YouTube conectado
  python main.py contas                         -> mostra os perfis do Instagram conectados
  python main.py publicar                       -> rodada normal (é isso que o agendador do Windows executa):
                                                   1) YouTube: sobe PROGRAMADO o que vai ao ar nas próximas 24h
                                                   2) publica nas redes o que já chegou na Data Postar
  python main.py publicar --linha 936           -> processa só essa linha (programa se a data for futura)
  python main.py publicar --linha 936 --teste   -> envia como PRIVADO, sem data, sem mexer na planilha
"""
import argparse
import logging
import sys

import config
from services import videos
from services import trials
from services.publishers import instagram, tiktok, youtube
from services.sheets import Conteudo, PlanilhaConteudos, Status, _normalizar as _n, status_efetivo, tentativas
from utils import registro
from utils.logger import configurar_logs

log = logging.getLogger("robo")


def _youtube(video, item, teste):
    if teste:
        return youtube.publicar_short(video, item.titulo_ok, item.legenda, item.tags, privacidade="private")
    return youtube.publicar_short(video, item.titulo_ok, item.legenda, item.tags, publicar_em=item.data_postar_dt)


def _instagram(rede):
    def publicar(video, item, teste):
        conta = instagram.contas_configuradas().get(rede)
        if not conta:
            raise RuntimeError(f"{rede}: INSTAGRAM_ID/META_TOKEN não preenchidos no .env")
        if teste:
            log.warning("Instagram não tem modo privado: o --teste PUBLICA de verdade no perfil")
        # collab só no perfil principal; o @cortes sai sem convite
        colab = item.colaboradores if rede == "instagram" and not getattr(item, "_para_cortes", False) else []
        if colab:
            log.info("Linha %s: collab com %s (o convite precisa ser aceito no app)", item.linha, ", ".join(colab))
        if item.eh_imagem:  # carrossel/estático: "video" aqui é a lista de links das imagens
            return instagram.publicar_imagens(video, item.legenda, conta, colaboradores=colab)
        trial = rede == "instagram" and item.eh_trial and not getattr(item, "_para_cortes", False)
        if trial:
            log.info("Linha %s: publicando como TRIAL REEL (só não seguidores)", item.linha)
            from services import imagens
            hosp = imagens.Hospedagem()
            try:
                url = hosp.enviar(video.name, video.read_bytes())
                return instagram.publicar_reel(video, item.legenda, conta, trial=True, video_url=url)
            finally:
                hosp.apagar()
        # reels sempre por link: o envio direto (rupload) passou a falhar com "ProcessingFailedError"
        from services import imagens
        hosp = imagens.Hospedagem()
        try:
            url = hosp.enviar(video.name, video.read_bytes())
            return instagram.publicar_reel(video, item.legenda, conta, video_url=url, colaboradores=colab)
        finally:
            hosp.apagar()
    return publicar


def _facebook(video, item, teste):
    """Mesmo conteúdo do Instagram principal na página do Facebook."""
    from services.publishers import facebook
    if item.eh_imagem:  # "video" aqui é a lista de links das imagens já hospedadas
        return facebook.publicar_imagens(video, item.legenda)
    from services import imagens
    hosp = imagens.Hospedagem()
    try:
        url = hosp.enviar(video.name, video.read_bytes())
        return facebook.publicar_video(url, item.legenda)
    finally:
        hosp.apagar()


def _tiktok(video, item, teste):
    # sem auditoria o TikTok só aceita privado; no --teste força privado sempre
    return tiktok.publicar_video(video, item.legenda, privacidade="SELF_ONLY" if teste else None)


# rede -> função (caminho_video, item, teste) -> ID do post
PUBLICADORES = {
    "youtube": _youtube,
    "instagram": _instagram("instagram"),
    "instagram2": _instagram("instagram2"),
    "tiktok": _tiktok,
    "facebook": _facebook,
}
# redes que aceitam programar com antecedência (as outras publicam na hora)
PROGRAMAVEIS = {"youtube"}


def redes_do_item(item: Conteudo, redes: list[str]) -> list[str]:
    """instagram2 (@cortes) só entra se a coluna M "Guilherme 2" estiver preenchida.

    Linha com Trial = sim: só o perfil principal (como trial). O @cortes vem depois,
    pelo veredito do teste (ver services/trials.py).
    """
    if item.eh_imagem:  # carrossel/estático: Instagram e Facebook
        redes = [r for r in redes if r in ("instagram", "instagram2", "facebook")]
    if item.eh_trial or getattr(item, "_para_cortes", False):  # Facebook: só o que sai normal no principal
        redes = [r for r in redes if r != "facebook"]
    if item.eh_trial or getattr(item, "_para_cortes", False):  # teste e @cortes não vão para o YouTube
        redes = [r for r in redes if r != "youtube"]
    if getattr(item, "_para_cortes", False):
        return [r for r in redes if r == "instagram2"]
    if item.eh_trial or item.cortes_dt:
        # trial: @cortes depende do veredito; data na coluna "Guilherme 2": @cortes sai nessa data
        return [r for r in redes if r != "instagram2"]
    # "Guilherme 2" vazio ou "Não": fica só no principal
    marcado = _n(item.guilherme_2) not in {"", "nao", "n", "-", "x nao", "false", "0"}
    return [r for r in redes if r != "instagram2" or marcado]


_COTA_YT_ESGOTADA = False


# erros que não se resolvem tentando de novo (arquivo inexistente, linha mal preenchida)
_ERROS_PERMANENTES = ("FileNotFoundError", "não encontrado", "não é vídeo", "ValueError")


def _marcar_erro(planilha: PlanilhaConteudos, item: Conteudo, mensagem: str, campo: str) -> None:
    """Em vez de só marcar "erro", remarca a linha para daqui a pouco; na falha REPROGRAMAR_MAX vira "erro".

    Assim um erro passageiro (Instagram fora, conexão caída) não faz perder o conteúdo.
    """
    from datetime import datetime, timedelta
    from services.sheets import TZ
    atual = item.status_cortes if campo == "status_cortes" else item.status
    # a contagem vem de antes do "processando", que apaga o "Reprogramado N/M" do Status
    feitas = getattr(item, "_falhas", {}).get(campo, tentativas(atual))
    permanente = any(p in mensagem for p in _ERROS_PERMANENTES)
    if permanente or feitas + 1 >= config.REPROGRAMAR_MAX:
        motivo = "erro que não se resolve sozinho" if permanente else f"falhou {feitas + 1}x"
        planilha.atualizar_status(item, Status.ERRO, f"{mensagem} ({motivo}; reprograme manualmente)", campo=campo)
        return
    n = feitas + 1
    nova = (datetime.now(TZ) + timedelta(hours=config.REPROGRAMAR_HORAS * n))
    nova = nova.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)  # hora cheia seguinte
    nova_txt = nova.strftime("%d/%m/%Y %H:%M:%S")
    campo_data = "guilherme_2" if campo == "status_cortes" or getattr(item, "_para_cortes", False) else "data_postar"
    antiga = item.guilherme_2 if campo_data == "guilherme_2" else item.data_postar
    if campo_data == "guilherme_2" and not item.cortes_dt:
        campo_data = None  # trial sem data no @cortes: o robô já tenta de novo pelo veredito
    try:
        if campo_data:
            planilha.atualizar(item, **{campo_data: nova_txt})
        planilha.atualizar_status(
            item, f"Reprogramado {n}/{config.REPROGRAMAR_MAX}",
            f"{mensagem} | era {antiga or '-'}, nova tentativa {nova_txt if campo_data else 'na próxima execução'}",
            campo=campo)
        log.warning("Linha %s: erro, reprogramada para %s (tentativa %s/%s)", item.linha, nova_txt, n, config.REPROGRAMAR_MAX)
    except Exception:
        log.exception("Linha %s: não consegui reprogramar; marcando erro", item.linha)
        planilha.atualizar_status(item, Status.ERRO, mensagem, campo=campo)


def _ja_saiu(item: Conteudo, rede: str) -> str | None:
    """Já publicado nessa rede? Um trial não conta para a linha da vencedora (reel normal, Trial vazio)."""
    pid = registro.ja_publicado(item.chave, rede)
    if pid and rede == "instagram" and not item.eh_trial:
        try:
            if pid in trials.ids_trial():
                return None
        except Exception:
            log.warning("Não consegui ler a aba Testes para conferir o post %s", pid)
    return pid


def publicar_linha(planilha: PlanilhaConteudos, item: Conteudo, redes: list[str], teste: bool,
                   antecipado: bool = False) -> bool:
    """Publica a linha nas redes indicadas.

    antecipado=True: só programa nas redes PROGRAMAVEIS e mantém o Status 'Pendente'.
    """
    video, temporario, sucesso, hospedagem = None, False, False, None
    erros, avisos = [], []
    item._falhas = {"status": tentativas(item.status), "status_cortes": tentativas(item.status_cortes)}
    redes = redes_do_item(item, redes)
    redes_agora = [r for r in redes if r in PROGRAMAVEIS] if antecipado else redes
    try:
        pendentes = redes_agora if teste else [r for r in redes_agora if not _ja_saiu(item, r)]
        if not pendentes:
            log.info("Linha %s: já publicada em %s", item.linha, ", ".join(redes_agora))
        else:
            if not teste and not antecipado:
                if getattr(item, "_para_cortes", False) and planilha.tem_status_cortes:
                    planilha.atualizar_status(item, Status.PROCESSANDO, None, campo="status_cortes")
                else:
                    planilha.atualizar_status(item, Status.PROCESSANDO)
            if item.eh_imagem:
                from services import imagens
                hospedagem = imagens.Hospedagem()
                video = [hospedagem.enviar(n, c) for n, c in imagens.obter(item.nome_arquivo)]
            else:
                video, temporario = videos.obter_video(item)
            for rede in pendentes:
                if rede == "youtube" and _COTA_YT_ESGOTADA:
                    avisos.append("youtube: cota do dia esgotada, não enviado")
                    continue
                try:
                    post_id = PUBLICADORES[rede](video, item, teste)
                    if not teste:
                        registro.marcar(item.chave, rede, post_id, item.linha)
                        if rede == "instagram" and item.eh_trial and not getattr(item, "_para_cortes", False):
                            trials.registrar(item, post_id)
                except Exception as e:
                    log.exception("Linha %s: falha no %s", item.linha, rede)
                    if rede in ("youtube", "facebook"):  # extras: não travam o Status do Instagram
                        if "Cota" in str(e):
                            globals()["_COTA_YT_ESGOTADA"] = True
                        avisos.append(f"{rede}: {e}")
                    else:
                        erros.append(f"{rede}: {e}")

        so_cortes_agora = getattr(item, "_para_cortes", False) and planilha.tem_status_cortes
        if not teste and so_cortes_agora:  # @cortes tem coluna própria: não mexe no Status do principal
            if erros:
                _marcar_erro(planilha, item, " | ".join(erros), "status_cortes")
            else:
                planilha.atualizar_status(item, Status.POSTADO, None, campo="status_cortes")
        elif not teste:
            if erros:
                _marcar_erro(planilha, item, " | ".join(erros), "status")
            elif not antecipado:
                em_teste = item.eh_trial and not getattr(item, "_para_cortes", False)
                planilha.atualizar_status(item, Status.EM_TESTE if em_teste else Status.POSTADO,
                                          " | ".join(avisos) or None)
        sucesso = not erros
        return sucesso

    except Exception as e:
        log.exception("Linha %s falhou", item.linha)
        if not teste:
            campo = "status_cortes" if getattr(item, "_para_cortes", False) and planilha.tem_status_cortes else "status"
            _marcar_erro(planilha, item, f"{type(e).__name__}: {e}", campo)
        return False
    finally:
        if hospedagem:
            hospedagem.apagar()
        if item.eh_imagem:
            pass
        elif temporario:
            videos.finalizar(video, True)  # apaga o baixado do Drive
        elif sucesso and not teste and not antecipado and video and \
                (getattr(item, "_para_cortes", False) or not (item.eh_trial or item.cortes_dt)):
            # trial ou @cortes com data: o vídeo fica na pasta até sair no @cortes
            # só sai da pasta quando todas as redes estiverem feitas
            if all(registro.ja_publicado(item.chave, r) for r in redes):
                videos.finalizar(video, False)


def cmd_publicar(args) -> int:
    redes = [r.strip() for r in (args.redes or config.REDES_ATIVAS).split(",") if r.strip()]
    if "facebook" in redes and not args.teste:
        try:
            from services.publishers import facebook
            facebook._pagina()
        except Exception as e:
            log.warning("Facebook fora: %s — o Instagram segue normal", e)
            redes = [r for r in redes if r != "facebook"]
    desconhecidas = set(redes) - PUBLICADORES.keys()
    if desconhecidas:
        log.error("Redes não implementadas: %s. Disponíveis: %s", desconhecidas, list(PUBLICADORES))
        return 2

    planilha = PlanilhaConteudos()
    tarefas: list[tuple[Conteudo, bool]] = []  # (item, antecipado)

    if args.linha:
        item = planilha.obter(args.linha)
        if item.problemas:
            log.error("Linha %s não pode ser publicada — falta: %s", item.linha, ", ".join(item.problemas))
            return 1
        from datetime import datetime
        from services.sheets import TZ
        futuro = item.data_postar_dt and item.data_postar_dt > datetime.now(TZ)
        tarefas.append((item, bool(futuro) and not args.teste and set(redes) <= PROGRAMAVEIS))
    else:
        # 1) o que já chegou na data -> todas as redes
        for item in planilha.buscar_para_publicar():
            tarefas.append((item, False))
        # 2) o que vai ao ar nas próximas horas -> programar nas redes que permitem
        if config.YOUTUBE_ANTECEDENCIA_HORAS > 0 and PROGRAMAVEIS & set(redes):
            for item in planilha.buscar_proximos(config.YOUTUBE_ANTECEDENCIA_HORAS):
                if not all(registro.ja_publicado(item.chave, r) for r in PROGRAMAVEIS & set(redes)):
                    tarefas.append((item, True))
        tarefas = tarefas[: config.MAX_POR_EXECUCAO]

    # trava dos trials: no máximo TRIAL_MAX_DIA por dia no perfil principal
    if any(i.eh_trial for i, _ in tarefas) and not args.teste:
        feitos = trials.trials_hoje()
        mantidas = []
        for item, antecipado in tarefas:
            if item.eh_trial and not antecipado:
                if feitos >= config.TRIAL_MAX_DIA:
                    log.warning("Linha %s: limite de %s trials por dia atingido, fica para amanhã",
                                item.linha, config.TRIAL_MAX_DIA)
                    continue
                feitos += 1
            mantidas.append((item, antecipado))
        tarefas = mantidas

    if not args.linha and not args.teste:
        _rodar_trials(planilha, redes)

    if not tarefas:
        log.info("Nada para publicar ou programar agora.")
        return 0

    log.info("%s tarefa(s) — redes: %s%s", len(tarefas), ", ".join(redes), " [TESTE]" if args.teste else "")
    ok = 0
    for item, antecipado in tarefas:
        log.info("Linha %s (%s) -> %s", item.linha, item.data_postar,
                 "programar" if antecipado else "publicar")
        ok += publicar_linha(planilha, item, redes, args.teste, antecipado)
    log.info("Fim: %s ok, %s com erro", ok, len(tarefas) - ok)
    return 0 if ok == len(tarefas) else 1


_ULTIMA_SUB = None  # horário da última vaga preenchida nesta execução (para não juntar dois de uma vez)


def _substituir_no_cortes(planilha: PlanilhaConteudos, vaga: Conteudo) -> bool:
    """Um trial que não vai para o @cortes deixa a vaga vazia. Puxa para ela o conteúdo só-@cortes
    pendente programado mais lá na frente (o fim da fila), para a grade não ficar com buraco."""
    from datetime import datetime, timedelta
    from services.sheets import TZ
    agora = datetime.now(TZ)
    candidatos = [c for c in planilha.listar(Status.PENDENTE, Status.AGENDADO)
                  if c.so_cortes and c.cortes_dt and c.cortes_dt > agora + timedelta(hours=24)
                  and status_efetivo(c.status_cortes) in ("", Status.PENDENTE) and not c.problemas
                  and not registro.ja_publicado(c.chave, "instagram2")]
    if not candidatos:
        log.info("Linha %s: sem conteúdo do @cortes na fila para ocupar a vaga", vaga.linha)
        return False
    sub = max(candidatos, key=lambda c: c.cortes_dt)
    global _ULTIMA_SUB
    hora = max(vaga.cortes_dt, agora)
    if _ULTIMA_SUB is not None and hora < _ULTIMA_SUB + timedelta(hours=1):
        hora = _ULTIMA_SUB + timedelta(hours=1)  # já preenchi uma vaga agora: esta vai 1h depois
    _ULTIMA_SUB = hora
    quando = hora.strftime("%d/%m/%Y %H:%M:%S")
    era = sub.guilherme_2
    planilha.atualizar(sub, guilherme_2=quando)
    planilha.atualizar_status(sub, Status.PENDENTE, f"Puxado de {era} para a vaga da linha {vaga.linha} "
                              "(trial que não foi para o @cortes)", campo="status_cortes")
    log.info("Linha %s (era %s) ocupa a vaga do @cortes da linha %s em %s", sub.linha, era, vaga.linha, quando)
    return True


def _rodar_trials(planilha: PlanilhaConteudos, redes: list[str]) -> None:
    """Lê os testes em andamento e manda para o @cortes o que o veredito mandou."""
    if "instagram" not in redes:
        return
    try:
        trials.corrigir_linhas(planilha.listar())
    except Exception:
        log.exception("Falha ao conferir as linhas da aba Testes")
    try:
        trials.ler()
    except Exception:
        log.exception("Falha ao ler os trials (a publicação continua)")
    try:
        from services import vencedoras
        vencedoras.rodar(planilha)
    except Exception:
        log.exception("Falha ao escolher as versões vencedoras (a publicação continua)")
    if "instagram2" not in redes:
        return
    # 1) data marcada na coluna "Guilherme 2" (ex.: 7 dias depois da principal)
    vereditos = trials.vereditos_por_linha()
    feitos = 0
    for item in planilha.buscar_cortes_agendados():
        if feitos >= config.MAX_POR_EXECUCAO:
            break
        if registro.ja_publicado(item.chave, "instagram2"):
            continue
        pend = {_n(Status.PENDENTE), _n(Status.AGENDADO)}
        sc = status_efetivo(item.status_cortes)
        if sc in (Status.POSTADO, Status.EM_TESTE) and sc == item.status_norm:
            # Status Cortes igual ao Status do principal e o robô nunca postou no @cortes:
            # foi copiado da coluna H (não é post real). Vale como pendente.
            log.warning("Linha %s: Status Cortes '%s' copiado do principal, sem post no @cortes; tratando como pendente",
                        item.linha, item.status_cortes)
            sc = Status.PENDENTE
        if sc and sc not in pend:
            continue  # Status Cortes: postado, erro, manual... (só "Pendente" ou vazio seguem)
        if item.so_cortes:
            # Data Postar vazia + data na "Guilherme 2": só @cortes
            if not sc and item.status_norm not in pend:
                continue
            if item.problemas:
                log.warning("Linha %s (só @cortes) ignorada — falta: %s", item.linha, ", ".join(item.problemas))
                continue
        elif not sc and not registro.ja_publicado(item.chave, "instagram"):
            continue  # Status Cortes vazio: só segue o que o próprio robô publicou na principal
        elif item.eh_trial:
            v = vereditos.get(item.linha, "")
            if v not in (trials.VENCEU, trials.MEIO):
                # perdeu no gancho (ou teste sem veredito): não repostar, mas sem deixar buraco na grade
                motivo = "perdeu no gancho" if v == trials.GANCHO else "teste sem veredito"
                planilha.atualizar_status(item, f"Não vai ({motivo})",
                                          f"Trial {motivo}: não foi para o @cortes", campo="status_cortes")
                log.info("Linha %s: %s, não vai para o @cortes", item.linha, motivo)
                _substituir_no_cortes(planilha, item)
                continue
        item._para_cortes = True
        log.info("Linha %s: @cortes na data da coluna Guilherme 2 (%s)", item.linha, item.guilherme_2)
        if publicar_linha(planilha, item, ["instagram2"], teste=False):
            feitos += 1
            if item.eh_trial:
                trials.marcar_cortes_por_linha(item.linha, "postado " + __import__("datetime").datetime.now().strftime("%d/%m %H:%M"))

    # 2) trials sem data na coluna "Guilherme 2": o veredito mandou para o @cortes.
    #    Em vez de postar na hora (vários de uma vez), encaixa no próximo horário livre da grade.
    pend = trials.pendentes_para_cortes()
    if not pend:
        return
    from datetime import datetime, timedelta
    from services.sheets import TZ
    todos = planilha.listar()
    ocupadas = {c.cortes_dt.strftime("%Y-%m-%d %H") for c in todos if c.cortes_dt}
    hora = datetime.now(TZ).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    for linha_testes, linha in pend:
        try:
            item = planilha.obter(linha)
            if item.cortes_dt:
                continue  # tem data própria, tratado acima
            while hora.strftime("%Y-%m-%d %H") in ocupadas or not (8 <= hora.hour <= 22):
                hora += timedelta(hours=1)
            txt = hora.strftime("%d/%m/%Y %H:%M:%S")
            planilha.atualizar(item, guilherme_2=txt, status_cortes=Status.PENDENTE)
            ocupadas.add(hora.strftime("%Y-%m-%d %H"))
            trials.marcar_cortes(linha_testes, "programado " + hora.strftime("%d/%m %H:%M"))
            log.info("Linha %s (trial, veredito -> @cortes) encaixada no @cortes em %s", linha, txt)
        except Exception:
            log.exception("Linha %s: falha ao programar no @cortes", linha)


def cmd_teste_trial(args) -> int:
    """Cria (sem publicar) o contêiner de trial de uma linha, por link público. Confere se o Instagram aceita."""
    from services import imagens
    from services.publishers.instagram import contas_configuradas, criar_container_trial
    planilha = PlanilhaConteudos()
    item = planilha.obter(args.linha) if args.linha else next(
        (i for i in reversed(planilha.listar()) if i.eh_trial and not i.eh_imagem and i.drive_file_id), None)
    if not item:
        log.error("Nenhuma linha de trial com vídeo achada")
        return 1
    log.info("Teste de trial com %s", item)
    video, temporario = videos.obter_video(item)
    hosp = imagens.Hospedagem()
    try:
        url = hosp.enviar(video.name, video.read_bytes())
        cid = criar_container_trial(url, item.legenda, contas_configuradas()["instagram"])
        log.info("OK: Instagram processou o trial (contêiner %s), NÃO publicado", cid)
        return 0
    except Exception:
        log.exception("Teste de trial falhou")
        return 1
    finally:
        hosp.apagar()
        if temporario:
            videos.finalizar(video, True)


def cmd_teste_imagens(_args) -> int:
    """Prepara no Instagram (sem publicar) o próximo carrossel/estático Pendente: confere imagens e links."""
    from services import imagens
    from services.publishers.instagram import API, _checar, _esperar, contas_configuradas, token_atual
    import requests
    planilha = PlanilhaConteudos()
    itens = [i for i in planilha.listar(Status.PENDENTE, Status.AGENDADO) if i.eh_imagem]
    if not itens:
        log.info("Nenhum carrossel/estático Pendente")
        return 0
    falhas = 0
    for item in itens:
        log.info("%s -> falta: %s", item, ", ".join(item.problemas) or "nada")
    item = next((i for i in itens if not i.problemas), None)
    if not item:
        return 1
    conta = contas_configuradas()["instagram"]
    token = token_atual(conta)
    hosp = imagens.Hospedagem()
    try:
        urls = [hosp.enviar(n, c) for n, c in imagens.obter(item.nome_arquivo)]
        for url in urls:
            cid = _checar(requests.post(f"{API}/{conta['ig_id']}/media", data={
                "image_url": url, "is_carousel_item": "true" if len(urls) > 1 else "false",
                "access_token": token}, timeout=120))["id"]
            _esperar(cid, token)
            log.info("Instagram aceitou %s (contêiner %s, NÃO publicado)", url.rsplit("/", 1)[-1], cid)
    except Exception:
        log.exception("Teste de imagens falhou")
        falhas = 1
    finally:
        hosp.apagar()
    return falhas


def cmd_checar_metricas(_args) -> int:
    """Lê as métricas do último Reel do perfil principal (confere a permissão instagram_manage_insights)."""
    import requests
    conta = instagram.contas_configuradas().get("instagram")
    dados = instagram._checar(requests.get(f"{instagram.API}/{conta['ig_id']}/media", params={
        "fields": "id,media_product_type,timestamp,permalink", "limit": 25,
        "access_token": instagram.token_atual(conta)}, timeout=30))
    reels = [m for m in dados.get("data", []) if m.get("media_product_type") == "REELS"]
    if not reels:
        print("\nNenhum Reel recente encontrado.\n")
        return 1
    m = reels[0]
    print(f"\nÚltimo Reel: {m.get('timestamp')}  {m.get('permalink')}")
    try:
        met = instagram.metricas_reel(m["id"], conta)
    except Exception as e:
        print(f"\nFALHOU: {e}\n(o token precisa da permissão instagram_manage_insights)\n")
        return 1
    for k in ("views", "reach", "shares", "saved", "likes", "comments", "tempo_medio_s"):
        print(f"  {k:<14} {met.get(k)}")
    falta = [k for k in ("views", "reach", "shares", "tempo_medio_s") if met.get(k) is None]
    print("\nOK: o robô consegue ler as métricas." if not falta else f"\nAtenção: faltaram {falta}.")
    print()
    return 0


def cmd_diagnostico_upload(args) -> int:
    """Sobe o vídeo da linha em 3 jeitos diferentes SEM PUBLICAR (contêiner expira sozinho em 24h)."""
    import json as _json, time as _time, requests
    planilha = PlanilhaConteudos()
    item = planilha.obter(args.linha)
    video, temp = videos.obter_video(item)
    conta = instagram.contas_configuradas()["instagram"]
    token, ig = instagram.token_atual(conta), conta["ig_id"]
    tam = video.stat().st_size
    print(f"\nVídeo: {video.name} ({tam/1e6:.1f} MB)\n")

    def tentar(nome, campos, modo):
        print(f"--- {nome}")
        t0 = _time.time()
        r = requests.post(f"{instagram.API}/{ig}/media", data={**campos, "access_token": token}, timeout=60)
        print("  contêiner:", r.status_code, r.text[:300])
        if r.status_code >= 400:
            return
        cid = r.json()["id"]
        h = {"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(tam)}
        if modo == "bytes":
            corpo = video.read_bytes()
            h["Content-Type"] = "application/octet-stream"
        else:
            corpo = open(video, "rb")
        try:
            u = requests.post(f"{instagram.RUPLOAD}/{cid}", data=corpo, headers=h, timeout=900)
            print(f"  upload ({modo}): {u.status_code} em {_time.time()-t0:.0f}s ->", u.text[:300])
        except Exception as e:
            print("  upload falhou:", e)
            return
        for _ in range(30):
            st = requests.get(f"{instagram.API}/{cid}", params={"fields": "status_code,status", "access_token": token}, timeout=30).json()
            if st.get("status_code") in ("FINISHED", "ERROR", "EXPIRED"):
                break
            _time.sleep(10)
        print("  processamento:", st, "\n")

    base = {"media_type": "REELS", "upload_type": "resumable", "caption": "teste", "share_to_feed": "true"}
    tentar("1) Reel normal, arquivo em streaming", base, "stream")
    tentar("2) Reel normal, arquivo em bytes", base, "bytes")
    tentar("3) Trial, arquivo em bytes", {**base, "trial_params": _json.dumps({"graduation_strategy": "MANUAL"})}, "bytes")
    print("Nada foi publicado. Copie tudo acima e mande para o Claude.\n")
    return 0


def cmd_ler_trials(_args) -> int:
    resumo = trials.ler()
    if not resumo:
        print("\nNenhum trial em andamento na aba Testes.\n")
        return 0
    print()
    for x in resumo:
        tempo = "-" if x["tempo_s"] is None else f'{x["tempo_s"]}s'
        cm = "-" if x["comp_mil"] is None else x["comp_mil"]
        print(f'Linha {x["linha_conteudos"]:>5} | {x["veredito"]:<22} | tempo {tempo:>6} | compart./mil {cm:>6} | {x["video"]}')
    print("\nDetalhes e o que fazer: aba 'Testes' da planilha.\n")
    return 0


def cmd_contas(_args) -> int:
    contas = instagram.contas_configuradas()
    if not contas:
        print("\nNenhum perfil do Instagram no .env (INSTAGRAM_ID_1 + META_TOKEN_1).\n")
        return 1
    for rede, conta in contas.items():
        try:
            i = instagram.info_conta(conta)
            print(f"{rede}: @{i.get('username')}  seguidores={i.get('followers_count')}  posts={i.get('media_count')}  id={i.get('id')}")
        except Exception as e:
            print(f"{rede}: ERRO — {e}")
    print(f"Redes ativas: {config.REDES_ATIVAS}\n")
    return 0


def cmd_salvar_token(_args) -> int:
    """Lê o token copiado (Ctrl+C / botão Copiar) e grava META_TOKEN no .env, sem mostrar na tela."""
    import re as _re
    import subprocess
    token = ""
    try:
        token = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                               capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        pass
    if not token:
        try:
            import tkinter
            r = tkinter.Tk(); r.withdraw(); token = r.clipboard_get().strip(); r.destroy()
        except Exception:
            pass
    token = (token or "").strip().strip('"').strip("'")
    valido = lambda t: bool(_re.fullmatch(r"EA[A-Za-z0-9_\-]{30,}", t))
    if not valido(token):
        print("Não achei o token na área de transferência.")
        print("1) No Chrome, clique em 'Copiar' na janela do token.")
        print("2) Volte aqui, clique com o BOTÃO DIREITO do mouse nesta janela (isso cola) e aperte Enter.")
        print("   (o token não aparece na tela enquanto você cola — é normal)\n")
        import getpass
        try:
            token = getpass.getpass("Token: ").strip().strip('"').strip("'")
        except Exception:
            token = input("Token: ").strip()
    if not valido(token):
        print(f"\nO texto colado não parece um token da Meta (tamanho {len(token)}, começa com '{token[:2]}').\n")
        return 1
    env = config.BASE_DIR / ".env"
    texto = env.read_text(encoding="utf-8")
    texto = _re.sub(r"^META_TOKEN=.*$", f"META_TOKEN={token}", texto, flags=_re.M)
    env.write_text(texto, encoding="utf-8")
    print(f"\nToken salvo no .env (termina em ...{token[-4:]}). Agora rode: python main.py descobrir-instagram\n")
    return 0


def cmd_descobrir(_args) -> int:
    """Descobre os IDs dos perfis e grava INSTAGRAM_ID_1/2 no .env."""
    if not config.META_TOKEN:
        print("\nMETA_TOKEN vazio no .env. Cole o token do usuário do sistema e rode de novo.\n")
        return 1
    contas = instagram.descobrir_contas(config.META_TOKEN, config.META_BUSINESS_ID)
    if not contas:
        print("\nNenhum perfil encontrado com esse token. Confira se os perfis foram atribuídos ao usuário do sistema.\n")
        return 1
    print("\nPerfis encontrados:")
    for c in contas:
        print(f"  @{c['username']}  id={c['id']}")
    alvo = {"guilhermecristoforeofc": "INSTAGRAM_ID_1", "cortes.guilhermecristofore": "INSTAGRAM_ID_2"}
    env = config.BASE_DIR / ".env"
    texto = env.read_text(encoding="utf-8")
    import re as _re
    for c in contas:
        chave = alvo.get(c["username"].lower())
        if chave:
            texto = _re.sub(rf"^{chave}=.*$", f"{chave}={c['id']}", texto, flags=_re.M)
            print(f"  -> {chave} = {c['id']} (@{c['username']})")
    env.write_text(texto, encoding="utf-8")
    print("\n.env atualizado. Agora rode: python main.py contas\n")
    return 0


def _ler_area_transferencia() -> str:
    import subprocess
    try:
        return subprocess.run(["powershell", "-NoProfile", "-Command", "Get-Clipboard"],
                              capture_output=True, text=True, timeout=15).stdout.strip()
    except Exception:
        pass
    try:
        import tkinter
        r = tkinter.Tk(); r.withdraw(); t = r.clipboard_get().strip(); r.destroy(); return t
    except Exception:
        return ""


def cmd_conectar_tiktok(_args) -> int:
    """Abre a autorização do TikTok; depois lê o código copiado e grava o token."""
    import webbrowser
    link = tiktok.link_autorizacao()
    print("\n1) Vai abrir o TikTok no navegador. Confira que é o perfil certo e clique em Autorizar.")
    print("2) Na página do Publicador Forja que aparecer, clique em 'Copiar código'.")
    print("3) Volte aqui e aperte Enter.\n")
    webbrowser.open(link)
    input("Depois de copiar o código, aperte Enter... ")
    codigo = _ler_area_transferencia().strip().strip('"')
    if len(codigo) < 20:
        codigo = input("Não achei o código copiado. Cole aqui (botão direito) e Enter: ").strip()
    tok = tiktok.trocar_codigo(codigo)
    c = tiktok.info_criador()
    print(f"\nTikTok conectado: @{c.get('creator_username')} ({c.get('creator_nickname')})")
    print(f"Privacidade permitida agora: {', '.join(c.get('privacy_level_options') or [])}")
    print(f"Escopos: {tok.get('scope')}\n")
    return 0


def cmd_tiktok(_args) -> int:
    c = tiktok.info_criador()
    print(f"\nTikTok: @{c.get('creator_username')} ({c.get('creator_nickname')})")
    print(f"Privacidade permitida: {', '.join(c.get('privacy_level_options') or [])}")
    print(f"Duração máx. do vídeo: {c.get('max_video_post_duration_sec')}s\n")
    return 0


def cmd_teste_tiktok(_args) -> int:
    """Publica PRIVADO (Somente eu) no TikTok o primeiro vídeo achado na pasta videos (ou videos/postados)."""
    pastas = [config.VIDEOS_DIR, config.VIDEOS_DIR / "postados"]
    video = next((f for d in pastas if d.exists() for f in sorted(d.iterdir())
                  if f.suffix.lower() in (".mp4", ".mov", ".m4v", ".webm")), None)
    if not video:
        print("\nNenhum vídeo na pasta videos. Coloque um .mp4 lá e rode de novo.\n")
        return 1
    print(f"\nEnviando PRIVADO para o TikTok: {video.name}\n(pode levar 1-3 min)\n")
    pid = tiktok.publicar_video(video, "Teste do robô de publicação", privacidade="SELF_ONLY")
    print(f"\nOK! Enviado ({pid}). Confira no app do TikTok > seu perfil > vídeos privados (cadeado).\n")
    return 0


def cmd_kit_tiktok(args) -> int:
    from services import kit_tiktok
    caminho = kit_tiktok.gerar(args.dias)
    print(f"\nKit gerado: {caminho}\n")
    return 0


def cmd_canal(_args) -> int:
    c = youtube.canal_conectado()
    print(f"\nCanal do YouTube: {c['nome']}  (inscritos: {c['inscritos']}, id: {c['id']})")
    print(f"Programar com antecedência: {config.YOUTUBE_ANTECEDENCIA_HORAS:g}h\n")
    return 0


def main() -> int:
    configurar_logs()
    p = argparse.ArgumentParser(description="Robô de publicação de vídeos curtos")
    sub = p.add_subparsers(dest="comando", required=True)

    pp = sub.add_parser("publicar", help="Rodada normal de publicação")
    pp.add_argument("--linha", type=int, help="Processar só esta linha")
    pp.add_argument("--redes", help="Ex.: youtube  (padrão: REDES_ATIVAS do .env)")
    pp.add_argument("--teste", action="store_true", help="Envia como privado sem data e não altera a planilha")
    pp.set_defaults(func=cmd_publicar)

    sub.add_parser("canal", help="Mostra o canal do YouTube conectado").set_defaults(func=cmd_canal)
    pk = sub.add_parser("kit-tiktok", help="Gera a página de agendamento manual do TikTok")
    pk.add_argument("--dias", type=int, help="Quantos dias à frente (padrão TIKTOK_DIAS do .env)")
    pk.set_defaults(func=cmd_kit_tiktok)
    sub.add_parser("conectar-tiktok", help="Autoriza o robô no TikTok").set_defaults(func=cmd_conectar_tiktok)
    sub.add_parser("teste-tiktok", help="Posta um vídeo PRIVADO de teste no TikTok").set_defaults(func=cmd_teste_tiktok)
    sub.add_parser("tiktok", help="Mostra o perfil do TikTok conectado").set_defaults(func=cmd_tiktok)
    sub.add_parser("contas", help="Mostra os perfis do Instagram conectados").set_defaults(func=cmd_contas)
    pd = sub.add_parser("diagnostico-upload", help="Testa o envio do vídeo sem publicar")
    pd.add_argument("--linha", type=int, required=True)
    pd.set_defaults(func=cmd_diagnostico_upload)
    pt = sub.add_parser("teste-trial", help="Testa o trial por link sem publicar")
    pt.add_argument("--linha", type=int)
    pt.set_defaults(func=cmd_teste_trial)
    sub.add_parser("teste-imagens", help="Testa carrossel/estático sem publicar").set_defaults(func=cmd_teste_imagens)
    sub.add_parser("checar-metricas", help="Confere se o token lê as métricas").set_defaults(func=cmd_checar_metricas)
    sub.add_parser("ler-trials", help="Lê as métricas dos trial reels e dá o veredito").set_defaults(func=cmd_ler_trials)
    sub.add_parser("salvar-token", help="Grava no .env o token copiado da Meta").set_defaults(func=cmd_salvar_token)
    sub.add_parser("descobrir-instagram", help="Acha os IDs dos perfis e grava no .env").set_defaults(func=cmd_descobrir)

    args = p.parse_args()
    try:
        return args.func(args)
    except Exception as e:
        log.exception("Comando '%s' falhou", args.comando)
        print(f"\nERRO: {e}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
