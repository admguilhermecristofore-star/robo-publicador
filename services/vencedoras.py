"""Escolhe a versão vencedora de cada vídeo testado em trial e põe a vencedora na grade.

Desde 10/12/2026 cada vídeo bruto sai em várias versões (ex.: "C0098 - ....mp4" e
"C0098 - ... (modelo Ygor).mp4", "viral5A.mp4" e "viral5B.mp4"), todas como trial no
perfil principal. Quando a última versão do grupo completa 48h:

  1. vence a de mais views (diferença < 10%: desempata por compart./mil);
  2. a vencedora ganha uma linha NOVA na aba Conteúdos (pendente, sem Trial, para sair
     como reel normal), no mesmo turno do teste, 2 dias depois;
  3. as perdedoras são arquivadas na aba Testes;
  4. tudo fica registrado na aba "Vencedoras".

Com VENCEDORAS_MODO_TESTE=true só escreve o log (não cria linha nem mexe na aba Testes).
"""
from __future__ import annotations

import difflib
import logging
import re
from datetime import datetime, timedelta

import gspread
from gspread.utils import rowcol_to_a1

import config
from services import trials
from services.google_auth import obter_credenciais
from services.sheets import TZ, PlanilhaConteudos, Status, _normalizar, parse_data

log = logging.getLogger(__name__)

ABA = "Vencedoras"
CABECALHO = ["Data", "Grupo", "Linhas das versões", "Views de cada uma", "Vencedora",
             "Linha nova criada", "Horário marcado", "Modo", "Observação"]
FMT = "%d/%m/%Y %H:%M:%S"

TURNOS = {  # turno do teste -> horários da vaga da vencedora
    "manha": (8, 9, 10),
    "tarde": (13, 14, 15),
    "noite": (18, 19, 20),
}
GRADE = range(7, 20)  # grade do principal: 7h às 19h (o turno da noite vai até 20h)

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


# ---------------------------------------------------------------------------
# Grupos
# ---------------------------------------------------------------------------
def grupo(nome: str) -> str:
    """'C0098 - Seu funcionário ... (modelo Ygor).mp4' -> 'C0098'; 'viral5B.mp4' -> 'viral5'."""
    n = (nome or "").strip().split("\\")[-1].split("/")[-1]
    n = re.sub(r"\.(mp4|mov)$", "", n, flags=re.I).strip()
    m = re.match(r"^(C\d{3,5})(?:[A-Ca-c])?\b", n, flags=re.I)
    if m:
        return m.group(1).upper()
    n = re.sub(r"\s*\((modelo [^)]*|v\d+)\)\s*$", "", n, flags=re.I).strip()
    n = re.sub(r"(?<=\d)[A-Ca-c]$", "", n)
    return _normalizar(n)


def _parecido(a: str, b: str) -> bool:
    a, b = _normalizar(a)[:400], _normalizar(b)[:400]
    if len(a) < 30 or len(b) < 30:
        return True  # sem transcrição útil: fica pelo nome
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.5


def _turno(hora: int) -> str:
    return "manha" if hora < 12 else "tarde" if hora < 17 else "noite"


def _eh_video(c) -> bool:
    return not c.eh_imagem


# ---------------------------------------------------------------------------
# Vaga
# ---------------------------------------------------------------------------
def _vaga(itens, base: datetime, agora: datetime, reservas: list | None = None) -> datetime | None:
    """Primeiro horário livre: mesmo turno, 2 dias depois; senão os dias seguintes;
    senão qualquer hora livre da grade (7h–19h) a partir do mesmo dia."""
    ocupados = [(c.data_postar_dt, _eh_video(c)) for c in itens
                if c.data_postar_dt and _normalizar(c.status) not in ("vetado", "vetada")]
    ocupados += [(t, True) for t in (reservas or [])]  # vagas já dadas a outros grupos nesta rodada

    def livre(t: datetime) -> bool:
        if t < agora + timedelta(hours=1):
            return False
        for d, video in ocupados:
            if d == t:
                return False  # nada no mesmo minuto
            if video and abs((d - t).total_seconds()) < 3600:
                return False  # vídeos com pelo menos 1h entre eles
        return True

    turno = TURNOS[_turno(base.hour)]
    dia0 = (base + timedelta(days=config.VENCEDORA_DIAS_DEPOIS)).replace(minute=0, second=0, microsecond=0)
    hoje = agora.replace(hour=0, minute=0, second=0, microsecond=0)
    if dia0 < hoje:
        dia0 = dia0.replace(year=hoje.year, month=hoje.month, day=hoje.day)  # teste antigo: a partir de hoje
    for extra in range(7):
        for h in turno:
            t = (dia0 + timedelta(days=extra)).replace(hour=h)
            if livre(t):
                return t
    for extra in range(7):
        for h in GRADE:
            t = (dia0 + timedelta(days=extra)).replace(hour=h)
            if livre(t):
                return t
    return None


# ---------------------------------------------------------------------------
# Rodada
# ---------------------------------------------------------------------------
def _ja_logados() -> dict[str, str]:
    """{chave do grupo (grupo + linhas): modo} do que já está na aba Vencedoras."""
    out = {}
    for r in _aba().get_all_values()[1:]:
        r = r + [""] * (len(CABECALHO) - len(r))
        if r[1]:
            out[f"{r[1]}|{r[2]}"] = r[7]
    return out


def _testes_por_linha() -> dict[int, dict]:
    """Último registro da aba Testes de cada linha da aba Conteúdos."""
    out = {}
    for n, r in enumerate(trials._aba().get_all_values()[1:], start=2):
        r = r + [""] * (len(trials.CABECALHO) - len(r))
        if not r[trials.C["Linha"]].strip().isdigit():
            continue
        out[int(r[trials.C["Linha"]])] = {
            "linha_testes": n, "id": r[trials.C["ID do post"]].strip(),
            "publicado": trials._data(r[trials.C["Publicado em"]]),
            "views": trials._num(r[trials.C["Views"]]),
            "comp_mil": trials._num(r[trials.C["Compart./mil"]]),
            "veredito": r[trials.C["Veredito"]],
        }
    return out


def rodar(planilha: PlanilhaConteudos) -> int:
    """Fecha os grupos prontos. Devolve quantos grupos foram decididos nesta rodada."""
    agora = datetime.now(TZ)
    desde = parse_data(config.VENCEDORAS_DESDE) or datetime(2026, 12, 1, tzinfo=TZ)
    itens = planilha.listar()
    testes = _testes_por_linha()
    logados = _ja_logados()
    teste_mode = config.VENCEDORAS_MODO_TESTE

    # 1) versões: linhas de trial do principal, com data, a partir de VENCEDORAS_DESDE
    versoes = [c for c in itens if c.eh_trial and c.data_postar_dt and c.data_postar_dt >= desde
               and not c.nome_arquivo.upper().startswith("FORJA-")]
    por_grupo: dict[str, list] = {}
    for c in versoes:
        por_grupo.setdefault(grupo(c.nome_arquivo or c.link_drive), []).append(c)

    decididos = 0
    reservas: list[datetime] = []
    for g, membros in por_grupo.items():
        membros.sort(key=lambda c: c.data_postar_dt)
        # o mesmo vídeo pode ser testado de novo semanas depois: separa por janela de 36h
        blocos, atual = [], [membros[0]]
        for c in membros[1:]:
            if c.data_postar_dt - atual[-1].data_postar_dt > timedelta(hours=36):
                blocos.append(atual)
                atual = [c]
            else:
                atual.append(c)
        blocos.append(atual)

        for bloco in blocos:
            obs = []
            # confirmação pela transcrição: versão com texto muito diferente sai do grupo
            ref = next((c for c in bloco if len(c.transcricao) > 30), None)
            if ref:
                fora = [c for c in bloco if not _parecido(ref.transcricao, c.transcricao)]
                for c in fora:
                    obs.append(f"linha {c.linha} tem transcrição diferente, ficou de fora")
                bloco = [c for c in bloco if c not in fora]
            # duplicata (mesmo arquivo duas vezes) e linhas que não vão mais sair não seguram o grupo
            vistos, validos = set(), []
            for c in bloco:
                st = _normalizar(c.status)
                if c.chave in vistos:
                    obs.append(f"linha {c.linha} é o mesmo arquivo de outra versão, ignorada")
                    continue
                if st in ("erro", "vetado", "vetada"):
                    obs.append(f"linha {c.linha} com status '{c.status}', ignorada")
                    continue
                vistos.add(c.chave)
                validos.append(c)
            if not validos:
                continue

            # 2) o grupo fecha quando TODAS as versões têm 48h de trial
            aberto = False
            for c in validos:
                t = testes.get(c.linha)
                if not t or not t["publicado"]:
                    aberto = True  # ainda não saiu
                    break
                if agora - t["publicado"] < timedelta(hours=config.TRIAL_HORAS_DECISAO):
                    aberto = True
                    break
            if aberto:
                continue

            chave_log = f"{g}|{', '.join(str(c.linha) for c in validos)}"
            modo_logado = logados.get(chave_log)
            if modo_logado == "real" or (teste_mode and modo_logado):
                continue
            fechou = max(testes[c.linha]["publicado"] for c in validos) + timedelta(hours=config.TRIAL_HORAS_DECISAO)
            if not teste_mode and agora - fechou > timedelta(hours=config.VENCEDORAS_JANELA_HORAS):
                continue  # grupo antigo (de antes de sair do modo teste): não remarca para trás

            # 3) vencedora
            def views(c):
                return testes[c.linha]["views"] or 0
            ordem = sorted(validos, key=views, reverse=True)
            vence = ordem[0]
            if len(ordem) > 1 and views(ordem[0]) and \
                    (views(ordem[0]) - views(ordem[1])) / views(ordem[0]) < config.VENCEDORA_MARGEM:
                empate = [c for c in ordem if views(ordem[0]) and
                          (views(ordem[0]) - views(c)) / views(ordem[0]) < config.VENCEDORA_MARGEM]
                vence = max(empate, key=lambda c: testes[c.linha]["comp_mil"] or 0)
                obs.append("views com menos de 10% de diferença: desempate por compart./mil")
            perdedoras = [c for c in validos if c is not vence]

            # 4) vaga
            base = min(c.data_postar_dt for c in validos)
            vaga = _vaga(itens, base, agora, reservas)
            if vaga is not None:
                reservas.append(vaga)
            if vaga is None:
                obs.append("sem horário livre na grade nos próximos 7 dias")

            nova = ""
            if not teste_mode and vaga is not None:
                try:
                    nova = _criar_linha(planilha, vence, vaga)
                    itens = planilha.listar()  # a grade mudou: próximas vagas consideram esta
                    _arquivar(testes, vence, perdedoras, vaga, nova)
                except Exception as e:
                    log.exception("Grupo %s: falha ao pôr a vencedora na grade", g)
                    obs.append(f"falha ao criar a linha: {e}")
                    nova = ""

            _aba().append_row([
                agora.strftime(FMT), g,
                ", ".join(str(c.linha) for c in validos),
                ", ".join(f"{c.linha}: {int(views(c))}" for c in validos),
                str(vence.linha), str(nova),
                vaga.strftime(FMT) if vaga else "",
                "teste" if teste_mode else "real",
                "; ".join(obs),
            ], value_input_option="RAW")
            log.info("Grupo %s: vence a linha %s (%s views)%s", g, vence.linha, int(views(vence)),
                     f", na grade em {vaga:%d/%m %H:%M} (linha {nova})" if nova else
                     " [modo teste: só log]" if teste_mode else "")
            decididos += 1
    return decididos


def _localizar(planilha: PlanilhaConteudos, c) -> tuple[int, list[str]]:
    """Relê a aba e acha a linha da versão pela coluna B (+ link), logo antes de escrever."""
    valores = planilha.ws.get_all_values()
    cab = valores[0]
    col_b, col_m = cab.index("Nome do Arquivo"), cab.index("Link drive")
    cands = [(n, r) for n, r in enumerate(valores[1:], start=2)
             if len(r) > col_b and r[col_b].strip() == c.nome_arquivo.strip()]
    exatos = [(n, r) for n, r in cands if len(r) > col_m and r[col_m].strip() == c.link_drive.strip()]
    achados = exatos or cands
    if not achados:
        raise RuntimeError(f"linha de '{c.nome_arquivo}' não encontrada na planilha")
    n, r = min(achados, key=lambda x: abs(x[0] - c.linha))
    return n, r + [""] * (len(cab) - len(r))


def _criar_linha(planilha: PlanilhaConteudos, vence, vaga: datetime) -> int:
    """Linha nova = cópia da vencedora, pendente, sem Trial, na vaga; @cortes 7 dias depois."""
    _, r = _localizar(planilha, vence)
    cab = planilha.ws.row_values(1)
    col = {nome: i for i, nome in enumerate(cab)}
    nova = list(r)

    def pôr(nome, valor):
        if nome in col:
            nova[col[nome]] = valor

    pôr("Data Postar", vaga.strftime(FMT))
    pôr("Status", Status.PENDENTE)
    pôr("Trial", "")
    cortes = vence.guilherme_2.strip()
    pôr("Guilherme 2", "Não" if _normalizar(cortes) in ("nao", "") else
        (vaga + timedelta(days=7)).strftime(FMT))
    pôr("Status Cortes", "pendente")
    for nome in ("YouTube (Zernio)", "TikTok (Zernio)"):
        pôr(nome, "")
    resp = planilha.ws.append_row(nova, value_input_option="RAW", insert_data_option="INSERT_ROWS")
    alvo = (resp or {}).get("updates", {}).get("updatedRange", "")
    m = re.search(r"![A-Z]+(\d+)", alvo)
    linha = int(m.group(1)) if m else 0
    log.info("Vencedora '%s' copiada para a linha %s, pendente em %s", vence.nome_arquivo, linha, vaga.strftime(FMT))
    return linha


def _arquivar(testes: dict, vence, perdedoras, vaga: datetime, nova: int) -> None:
    """Aba Testes: perdedoras arquivadas; vencedora com o horário da grade."""
    ws = trials._aba()
    linhas = ws.get_all_values()
    ids = {r[trials.C["ID do post"]].strip(): n for n, r in enumerate(linhas[1:], start=2)
           if len(r) > trials.C["ID do post"]}
    lote = []

    def cel(n, campo, valor):
        lote.append({"range": rowcol_to_a1(n, trials.C[campo] + 1), "values": [[valor]]})

    for c in perdedoras:
        n = ids.get(testes[c.linha]["id"])
        if not n:
            continue
        if config.VENCEDORA_PERDEDORAS == "arquivar":
            cel(n, "Veredito", f"PERDEU PARA {vence.linha}")
            cel(n, "O que fazer", "arquivado")
        else:
            cel(n, "O que fazer", f"perdeu para a linha {vence.linha}; segue a regra do @cortes")
    n = ids.get(testes[vence.linha]["id"])
    if n:
        cel(n, "O que fazer", f"venceu o grupo: na grade em {vaga:%d/%m %H:%M} (linha {nova})")
        cel(n, "Liberado?", "grade")
    if lote:
        ws.batch_update(lote, value_input_option="RAW")
