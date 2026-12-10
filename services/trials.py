"""Trial reels: registro, leitura das métricas e veredito — aba "Testes" da planilha.

Fluxo:
  1. Linha da aba Conteúdos com a coluna "Trial" = sim  ->  o robô publica no perfil
     principal como trial reel (só não seguidores) e registra aqui. Status vira "em teste".
  2. A cada rodada, o robô lê as métricas de cada teste e atualiza a aba "Testes".
  3. Depois de TRIAL_HORAS_DECISAO horas, dá o veredito:
       VENCEU            -> você toca em "Compartilhar com seguidores" no app (1 toque)
                            e o robô manda para o @cortes 7 dias depois
       PERDEU NO GANCHO  -> refazer os 3 primeiros segundos e testar de novo
       PERDEU NO MEIO    -> o robô manda para o @cortes na próxima rodada
  4. No máximo TRIAL_VENCEDORES_DIA vencedores por dia recebem "LIBERAR HOJE".

O único passo manual: liberar o vencedor no app e escrever "sim" na coluna "Liberado?".
(A Meta ainda não permite liberar trial pela API.)
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import gspread
from gspread.utils import rowcol_to_a1

import config
from services.google_auth import obter_credenciais
from services.sheets import TZ

log = logging.getLogger(__name__)

ABA = "Testes"
CABECALHO = [
    "Publicado em", "Linha", "Vídeo", "ID do post", "Link",
    "Views", "Alcance", "Compart.", "Salvos", "Curtidas", "Coment.",
    "Tempo médio (s)", "Compart./mil", "Última leitura",
    "Veredito", "O que fazer", "Liberado?", "@cortes",
]
C = {nome: i for i, nome in enumerate(CABECALHO)}  # índice 0-based

VENCEU = "VENCEU"
GANCHO = "PERDEU NO GANCHO"
MEIO = "PERDEU NO MEIO"
FMT = "%d/%m/%Y %H:%M"

_ws = None


def _aba():
    global _ws
    if _ws is None:
        planilha = gspread.authorize(obter_credenciais()).open_by_key(config.SPREADSHEET_ID)
        try:
            _ws = planilha.worksheet(ABA)
        except gspread.WorksheetNotFound:
            _ws = planilha.add_worksheet(ABA, rows=1000, cols=len(CABECALHO))
            _ws.append_row(CABECALHO, value_input_option="RAW")
            _ws.freeze(rows=1)
            log.info("Aba '%s' criada na planilha", ABA)
    return _ws


def _data(texto: str) -> datetime | None:
    try:
        return datetime.strptime(texto.strip(), FMT).replace(tzinfo=TZ)
    except (ValueError, AttributeError):
        return None


def _num(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------
def registrar(item, post_id: str, link: str = "") -> None:
    agora = datetime.now(TZ).strftime(FMT)
    linha = [""] * len(CABECALHO)
    linha[C["Publicado em"]] = agora
    linha[C["Linha"]] = item.linha
    linha[C["Vídeo"]] = item.nome_arquivo or item.chave
    linha[C["ID do post"]] = str(post_id)
    linha[C["Link"]] = link
    linha[C["Veredito"]] = "em teste"
    _aba().append_row(linha, value_input_option="RAW")
    log.info("Trial registrado na aba Testes: linha %s, post %s", item.linha, post_id)


_ids = None


def ids_trial() -> set[str]:
    """IDs de post que foram trial (para a versão vencedora poder sair de novo como reel normal)."""
    global _ids
    if _ids is None:
        _ids = {r[C["ID do post"]].strip() for r in _aba().get_all_values()[1:]
                if len(r) > C["ID do post"] and r[C["ID do post"]].strip()}
    return _ids


def trials_hoje() -> int:
    hoje = datetime.now(TZ).date()
    return sum(1 for r in _aba().get_all_values()[1:]
               if r and (d := _data(r[C["Publicado em"]])) and d.date() == hoje)


# ---------------------------------------------------------------------------
# Veredito
# ---------------------------------------------------------------------------
def veredito(tempo_s, comp_mil) -> tuple[str, str]:
    """Aplica a régua da conta. Sem tempo médio (métrica indisponível), decide só por compartilhamento."""
    if tempo_s is None:
        if comp_mil is not None and comp_mil >= config.TRIAL_COMP_MIL_MIN:
            return VENCEU, "Liberar no app (régua só por compartilhamento: a Meta não devolveu o tempo médio)"
        return MEIO, "Vai para o @cortes (régua só por compartilhamento)"
    if tempo_s >= config.TRIAL_TEMPO_MIN_S and (comp_mil or 0) >= config.TRIAL_COMP_MIL_MIN:
        return VENCEU, "Liberar no app: abrir o Reel > Compartilhar com seguidores"
    if tempo_s < config.TRIAL_TEMPO_GANCHO_S:
        return GANCHO, "Refazer os 3 primeiros segundos com outro gancho e testar de novo"
    return MEIO, "Vai para o @cortes (o robô publica sozinho)"


def ler(conta: dict | None = None) -> list[dict]:
    """Atualiza métricas e vereditos de todos os testes em aberto. Devolve um resumo."""
    from services.publishers import instagram
    conta = conta or instagram.contas_configuradas().get("instagram")
    if not conta:
        log.error("Perfil principal não configurado (INSTAGRAM_ID_1)")
        return []

    ws = _aba()
    linhas = ws.get_all_values()
    agora = datetime.now(TZ)
    lote, resumo = [], []

    for n, r in enumerate(linhas[1:], start=2):
        r = r + [""] * (len(CABECALHO) - len(r))
        post_id, publicado = r[C["ID do post"]], _data(r[C["Publicado em"]])
        if not post_id or not publicado:
            continue
        if r[C["Veredito"]] in (VENCEU, GANCHO, MEIO) and r[C["Liberado?"]].strip():
            continue  # caso encerrado
        if r[C["Liberado?"]].strip().lower() == "n/a":
            continue  # não é teste (ex.: saiu como Reel normal)
        if r[C["Veredito"]].startswith("PERDEU PARA") or r[C["O que fazer"]].strip() == "arquivado":
            continue  # perdeu para outra versão do mesmo vídeo: arquivado
        horas = (agora - publicado).total_seconds() / 3600
        if horas > 24 * 10:
            continue  # testes velhos não são mais relidos

        try:
            m = instagram.metricas_reel(post_id, conta)
        except Exception as e:
            log.warning("Teste %s (linha %s): não consegui ler as métricas — %s", post_id, n, e)
            continue

        alcance = m.get("reach")
        comp = m.get("shares")
        comp_mil = round(comp / alcance * 1000, 1) if alcance and comp is not None else None
        valores = {
            "Link": m.get("permalink") or r[C["Link"]],
            "Views": m.get("views"), "Alcance": alcance, "Compart.": comp,
            "Salvos": m.get("saved"), "Curtidas": m.get("likes"), "Coment.": m.get("comments"),
            "Tempo médio (s)": m.get("tempo_medio_s"), "Compart./mil": comp_mil,
            "Última leitura": agora.strftime(FMT),
        }
        if horas >= config.TRIAL_HORAS_DECISAO and r[C["Veredito"]] not in (VENCEU, GANCHO, MEIO):
            v, acao = veredito(m.get("tempo_medio_s"), comp_mil)
            valores["Veredito"], valores["O que fazer"] = v, acao
        elif r[C["Veredito"]] not in (VENCEU, GANCHO, MEIO):
            valores["Veredito"] = f"em teste ({int(horas)}h de {int(config.TRIAL_HORAS_DECISAO)}h)"

        for campo, valor in valores.items():
            lote.append({"range": rowcol_to_a1(n, C[campo] + 1),
                         "values": [["" if valor is None else valor]]})
            if campo in C:
                r[C[campo]] = "" if valor is None else str(valor)
        resumo.append({"linha_testes": n, "linha_conteudos": r[C["Linha"]], "video": r[C["Vídeo"]],
                       "veredito": r[C["Veredito"]], "comp_mil": comp_mil,
                       "tempo_s": m.get("tempo_medio_s"), "liberado": r[C["Liberado?"]].strip()})

    # trava: no máximo N vencedores por dia na principal
    vencedores = sorted([x for x in resumo if x["veredito"] == VENCEU and not x["liberado"]],
                        key=lambda x: (x["comp_mil"] or 0, x["tempo_s"] or 0), reverse=True)
    for i, x in enumerate(vencedores):
        texto = ("LIBERAR HOJE às 12h: abrir o Reel > Compartilhar com seguidores > escrever 'sim' em Liberado?"
                 if i < config.TRIAL_VENCEDORES_DIA else "Venceu, mas a cota do dia acabou: liberar amanhã")
        lote.append({"range": rowcol_to_a1(x["linha_testes"], C["O que fazer"] + 1), "values": [[texto]]})

    if lote:
        ws.batch_update(lote, value_input_option="USER_ENTERED")
    log.info("Testes lidos: %s · vencedores aguardando liberação: %s", len(resumo), len(vencedores))
    return resumo


def _nome(v: str) -> str:
    import re
    v = (v or "").strip().lower()
    v = v[len("arquivo:"):] if v.startswith("arquivo:") else v
    return re.sub(r"\.(mp4|mov)$", "", v.split("\\")[-1].split("/")[-1]).strip()


def corrigir_linhas(itens) -> int:
    """A aba Conteúdos é reordenada (filtro/ordenar por data), e o número da linha guardado
    na aba Testes passa a apontar para outro conteúdo. Aqui cada teste é achado de novo pelo
    nome do vídeo (ou chave do Drive) e a coluna "Linha" é corrigida.
    Teste cujo vídeo não existe mais na planilha recebe aviso na coluna @cortes (o robô para de tentar).
    """
    por_linha = {i.linha: i for i in itens}
    por_nome: dict[str, list] = {}
    for i in itens:
        for k in {_nome(i.nome_arquivo), i.chave, _nome(i.chave)}:
            if k:
                por_nome.setdefault(k, []).append(i)
    ws = _aba()
    corrigidas = 0
    for n, r in enumerate(ws.get_all_values()[1:], start=2):
        r = r + [""] * (len(CABECALHO) - len(r))
        if r[C["@cortes"]].strip() or not r[C["Linha"]].strip().isdigit():
            continue
        video, linha = r[C["Vídeo"]].strip(), int(r[C["Linha"]])
        atual = por_linha.get(linha)
        if atual and video in {atual.nome_arquivo.strip(), atual.chave} | ({_nome(atual.nome_arquivo)} - {""}) \
                or atual and _nome(video) and _nome(video) == _nome(atual.nome_arquivo):
            continue
        cands = por_nome.get(_nome(video)) or por_nome.get(video) or []
        if cands:
            cands = sorted(cands, key=lambda i: (not i.eh_trial, abs(i.linha - linha)))
            nova = cands[0].linha
            ws.update_acell(rowcol_to_a1(n, C["Linha"] + 1), nova)
            log.warning("Testes: '%s' mudou da linha %s para a %s da aba Conteúdos", video, linha, nova)
            corrigidas += 1
        else:
            ws.update_acell(rowcol_to_a1(n, C["@cortes"] + 1), "vídeo não achado na planilha")
            log.warning("Testes: '%s' (linha %s) não está mais na aba Conteúdos", video, linha)
    return corrigidas


def pendentes_para_cortes() -> list[tuple[int, int]]:
    """[(linha_testes, linha_conteudos)] que devem ir para o @cortes agora.

    PERDEU NO MEIO -> já. VENCEU e liberado -> 7 dias depois da publicação do trial.
    """
    agora = datetime.now(TZ)
    saida = []
    for n, r in enumerate(_aba().get_all_values()[1:], start=2):
        r = r + [""] * (len(CABECALHO) - len(r))
        if r[C["@cortes"]].strip() or not r[C["Linha"]].strip().isdigit():
            continue
        publicado = _data(r[C["Publicado em"]])
        if r[C["Veredito"]] == MEIO:
            saida.append((n, int(r[C["Linha"]])))
        elif r[C["Veredito"]] == VENCEU and r[C["Liberado?"]].strip() and publicado \
                and agora - publicado >= timedelta(days=7):
            saida.append((n, int(r[C["Linha"]])))
    return saida


def vereditos_por_linha() -> dict[int, str]:
    """{linha da aba Conteúdos: veredito} (o teste mais recente de cada linha)."""
    saida = {}
    for r in _aba().get_all_values()[1:]:
        r = r + [""] * (len(CABECALHO) - len(r))
        if r[C["Linha"]].strip().isdigit():
            saida[int(r[C["Linha"]])] = r[C["Veredito"]]
    return saida


def marcar_cortes_por_linha(linha_conteudos: int, texto: str) -> None:
    linhas = _aba().get_all_values()
    for n in range(len(linhas), 1, -1):
        r = linhas[n - 1]
        if len(r) > C["Linha"] and r[C["Linha"]].strip() == str(linha_conteudos):
            marcar_cortes(n, texto)
            return


def marcar_cortes(linha_testes: int, texto: str) -> None:
    _aba().update_acell(rowcol_to_a1(linha_testes, C["@cortes"] + 1), texto)
