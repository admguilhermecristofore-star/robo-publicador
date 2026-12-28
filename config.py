"""Configurações centrais do robô (lidas do arquivo .env)."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# Pastas
TEMP_DIR = BASE_DIR / "temp"
LOGS_DIR = BASE_DIR / "logs"
TEMP_DIR.mkdir(exist_ok=True)

# Pasta com os vídeos prontos para subir (o nome do arquivo vai na coluna "Nome do Arquivo")
VIDEOS_DIR = Path(os.getenv("VIDEOS_DIR") or BASE_DIR.parent.parent / "videos")  # sistema -> bot_redes_sociais -> pasta principal
(VIDEOS_DIR / "postados").mkdir(parents=True, exist_ok=True)
# imagens de carrossel/estático (no PC: C:\Users\Usuario\Carrossel Forja\CALENDARIO)
CALENDARIO_DIR = Path(os.getenv("CALENDARIO_DIR") or Path.home() / "Carrossel Forja" / "CALENDARIO")
# legenda usada quando a coluna D (Descrição/Copy) está vazia ou só com "ok"
LEGENDA_PADRAO = os.getenv("LEGENDA_PADRAO") or (
    "O caos custa caro. E quem paga a conta é sempre o dono.\n\n"
    "Gestão, liderança e vendas para quem quer uma empresa que funcione sem depender de você o tempo todo.\n\n"
    "Salve este vídeo e mande para quem precisa ouvir isso.\n"
    "Siga @guilhermecristoforeofc\n\n"
    "#gestao #lideranca #empreendedorismo #donodeempresa #gestaodepessoas"
)
GITHUB_REPO = os.getenv("GITHUB_REPO", "admguilhermecristofore-star/robo-publicador")
LOGS_DIR.mkdir(exist_ok=True)

# Google
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "")
SHEET_NAME = os.getenv("SHEET_NAME", "Conteúdos")
TIMEZONE = os.getenv("TIMEZONE", "America/Sao_Paulo")
GOOGLE_CREDENTIALS_FILE = BASE_DIR / os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")
GOOGLE_TOKEN_FILE = BASE_DIR / os.getenv("GOOGLE_TOKEN_FILE", "token.json")

# Meta
INSTAGRAM_ID_1 = os.getenv("INSTAGRAM_ID_1", "")
META_TOKEN_1 = os.getenv("META_TOKEN_1", "")
INSTAGRAM_ID_2 = os.getenv("INSTAGRAM_ID_2", "")
META_TOKEN_2 = os.getenv("META_TOKEN_2", "")
FACEBOOK_PAGE_ID = os.getenv("FACEBOOK_PAGE_ID", "")
FACEBOOK_PAGE_TOKEN = os.getenv("FACEBOOK_PAGE_TOKEN", "")

# TikTok
TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY", "")
TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET", "")
TIKTOK_ACCESS_TOKEN = os.getenv("TIKTOK_ACCESS_TOKEN", "")
TIKTOK_REFRESH_TOKEN = os.getenv("TIKTOK_REFRESH_TOKEN", "")

# Publicação
REDES_ATIVAS = os.getenv("REDES_ATIVAS", "youtube")            # ex.: youtube,instagram,facebook,tiktok
YOUTUBE_PRIVACY = os.getenv("YOUTUBE_PRIVACY", "private")      # private | unlisted | public
MAX_POR_EXECUCAO = int(os.getenv("MAX_POR_EXECUCAO", "5"))     # trava de segurança por execução
YOUTUBE_ANTECEDENCIA_HORAS = float(os.getenv("YOUTUBE_ANTECEDENCIA_HORAS", "24"))  # 0 = não programa, publica na hora
FACEBOOK_PAGE_ID = os.getenv("FACEBOOK_PAGE_ID", "440544569132922")  # página ligada ao @guilhermecristoforeofc
META_API_VERSION = os.getenv("META_API_VERSION", "v23.0")
META_TOKEN = os.getenv("META_TOKEN", "")          # token do usuário do sistema (vale para os 2 perfis)
META_BUSINESS_ID = os.getenv("META_BUSINESS_ID", "6930898100278390")
TIKTOK_DIAS = int(os.getenv("TIKTOK_DIAS", "10"))  # quantos dias à frente o kit do TikTok mostra
REPROGRAMAR_MAX = int(os.getenv("REPROGRAMAR_MAX", "2"))  # falhas até marcar "erro" (antes disso, remarca sozinho)
REPROGRAMAR_HORAS = float(os.getenv("REPROGRAMAR_HORAS", "1"))  # nova tentativa N x esse intervalo depois
ATRASO_MAX_HORAS = float(os.getenv("ATRASO_MAX_HORAS", "12"))  # não publica sozinho o que atrasou mais que isso

# Trial reels (teste com não seguidores antes do feed)
TRIAL_HORAS_DECISAO = float(os.getenv("TRIAL_HORAS_DECISAO", "48"))  # quando o robô dá o veredito
TRIAL_TEMPO_MIN_S = float(os.getenv("TRIAL_TEMPO_MIN_S", "10"))      # tempo médio para vencer
TRIAL_COMP_MIL_MIN = float(os.getenv("TRIAL_COMP_MIL_MIN", "10"))    # compartilhamentos por mil de alcance para vencer
TRIAL_TEMPO_GANCHO_S = float(os.getenv("TRIAL_TEMPO_GANCHO_S", "7")) # abaixo disso o problema é o gancho
TRIAL_VENCEDORES_DIA = int(os.getenv("TRIAL_VENCEDORES_DIA", "2"))   # quantos liberar por dia na principal
# Vencedora entre as versões do mesmo vídeo (services/vencedoras.py)
VENCEDORAS_MODO_TESTE = os.getenv("VENCEDORAS_MODO_TESTE", "true").lower() in ("1", "true", "sim", "yes")
VENCEDORA_CRITERIO = os.getenv("VENCEDORA_CRITERIO", "views")         # desempate: compart./mil
VENCEDORA_MARGEM = float(os.getenv("VENCEDORA_MARGEM", "0.10"))        # diferença de views abaixo disso = empate
VENCEDORA_DIAS_DEPOIS = int(os.getenv("VENCEDORA_DIAS_DEPOIS", "2"))   # vaga: mesmo turno, N dias depois do teste
VENCEDORA_PERDEDORAS = os.getenv("VENCEDORA_PERDEDORAS", "arquivar")   # "arquivar" ou "cortes"
VENCEDORAS_DESDE = os.getenv("VENCEDORAS_DESDE", "01/12/2026")         # só grupos testados a partir desta data
VENCEDORAS_JANELA_HORAS = float(os.getenv("VENCEDORAS_JANELA_HORAS", "72"))  # fora do modo teste: só grupos recém-fechados
TRIAL_MAX_DIA = int(os.getenv("TRIAL_MAX_DIA", "13"))                 # trava: trials por dia no perfil principal
