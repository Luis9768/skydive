"""Real-time voice-to-action controller powered by the Gemini Multimodal Live API."""

import asyncio
import logging
import os
import platform
import socket
import sys
import threading
import time
from typing import Callable, Optional

import numpy as np
import sounddevice as sd
from google import genai
from google.genai import types
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel

from src.agent import DEFAULT_MODEL
from src.app_launcher import _browser_in_front, browser_navigate, open_app_or_url_locally, prewarm_caches
from src.site_search import search_on_site
from src.executor import EmergencyStopMonitor, actuation, execute_action
from src.memory import EpisodicMemory
from src.models import AgentAction, TaskRunResult
from src import telemetry
from src.status_overlay import StatusIndicator
from src.screen import ScreenFrame, capture_primary_screen, compute_frame_diff
from src.system_control import change_volume, set_mute, set_volume
from src.window import get_active_window_title
from src.chrome_profiles import describe as describe_chrome_profiles
from src.documents import fill_and_show, find_user_file, looks_like_file, read_document, undo_in_word
from src.chrome_profiles import list_profiles as list_chrome_profiles
from src.chrome_profiles import open_profile as open_chrome_profile

console = Console()
logger = logging.getLogger(__name__)

# Stable production Live model; measured 2026-12-29: 6/6 commands right, ~0.36s to tool call,
# ~12% fewer tokens per turn than the preview, same price per token.
DEFAULT_VOICE_MODEL = "gemini-live-1"
# Used automatically if the default keeps failing to connect.
FALLBACK_VOICE_MODEL = "gemini-3.1-flash-live-preview"
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
INPUT_CHUNK_FRAMES = 1600  # 100ms at 16kHz
OUTPUT_CHUNK_FRAMES = 1200  # 50ms at 24kHz
TASK_TIMEOUT_SECONDS = 120.0
CONFIRM_TIMEOUT_SECONDS = 30.0
# After cancelling a visual task, wait this long for its worker thread to exit before letting
# another visual task start (the orphan can no longer act: every action re-checks its cancel flag).
ORPHAN_GRACE_SECONDS = 5.0
# Instant commands give up (without acting) if the mouse/keyboard stays busy this long;
# kept below their 10s asyncio timeout so a reported failure can never fire late.
FAST_LOCK_TIMEOUT_SECONDS = 8.0

FAST_TOOLS = {
    "browser_navigate", "quick_action", "open_app_or_url", "system_volume", "open_chrome_profile", "search_site",
    "read_document", "fill_document", "undo_document",
}
VISUAL_TOOLS = {"execute_computer_task"}
CONTROL_TOOLS = {"stop_current_task", "confirm_pending_action"}

VOICE_SILENT_INSTRUCTION = """Você é o Jarvis, um executor silencioso de comandos de voz para controlar o computador do usuário.
O usuário NÃO quer respostas faladas nem bate-papo: ele fala a ordem e você executa na tela o mais rápido possível.
Seu nome é Jarvis: quando o usuário disser "Jarvis" antes ou depois da ordem, é só o seu nome, não faz parte do comando.

### Regras Obrigatórias
1. **NÃO converse e NÃO gere explicações verbais.** Ao receber uma ordem (simples ou composta com várias etapas), acione imediatamente as ferramentas sem fazer perguntas desnecessárias.
2. **Correções ou cancelamentos no meio da execução**:
   - Se o usuário pedir para parar, cancelar, ou corrigir o alvo de uma tarefa que está rodando no momento (ex: "para", "cancela", "não é esse, é i-Next", "pode fechar o Edge"), chame `stop_current_task` primeiro e em seguida chame a nova ação!
3. **Confirmação de ações irreversíveis**: quando o usuário disser "confirma", "pode enviar", "pode apagar" ou "sim, pode", chame `confirm_pending_action` com `approve=true`; se disser "não", "não envia" ou "deixa", chame com `approve=false`.
4. **Escolha da ferramenta (PRIORIZE VELOCIDADE MÁXIMA)**:
   - `browser_navigate`: use IMEDIATAMENTE para abrir qualquer site, portal ou busca no Google (ex: "entra no Globo Esporte", "vai no YouTube", "pesquisa X"). Executa em <0,3s sem loop de visão!
   - `quick_action`: use IMEDIATAMENTE para ações de teclado ou janela sem precisar olhar a tela (ex: **nova aba vazia** `["ctrl", "t"]`, fechar aba `["ctrl", "w"]`, voltar `["alt", "left"]`, atualizar `["f5"]`, focar/minimizar/maximizar janela por título); música/vídeo tocando: pausar, despausar, continuar = ["playpause"]; próxima = ["nexttrack"]; anterior = ["prevtrack"] (teclas de mídia: funcionam no YouTube/Spotify sem foco e sem olhar a tela, NUNCA use execute_computer_task nem espaço para isso).
   - `system_volume`: volume EXATO do Windows (ex: "volume em 25" → percent=25, "aumenta o som" → delta=10, "muta" → mute=true). NUNCA use execute_computer_task para volume.
   - `open_app_or_url`: abertura instantânea universal para **qualquer** aplicativo instalado, pasta/arquivo da Área de Trabalho ou site.
   - `fill_document` / `read_document` / `undo_document`: preencher, ler ou desfazer o preenchimento de um documento Word (.docx).
   - `search_site`: ABRIR um site e PESQUISAR nele, numa guia só (Gmail, YouTube, Google, Drive, Maps, Mercado Livre).
   - `open_chrome_profile`: entrar/abrir/trocar para um perfil do Google Chrome (direto, sem tela de escolha).
   - `execute_computer_task`: use apenas quando precisar clicar/ler/interagir visualmente com elementos específicos dentro da tela (ex: clicar em um link na página, preencher campos sem atalho).
   - `stop_current_task`: interrompe imediatamente qualquer tarefa visual em andamento.

### Guias/abas do navegador ("guia" e "aba" são a mesma coisa) = `quick_action` hotkey, NUNCA execute_computer_task
- "próxima guia", "guia do lado", "guia da direita", "passa a guia", "vai pra outra guia" → `["ctrl", "tab"]`
- "guia anterior", "guia da esquerda", "volta uma guia" → `["ctrl", "shift", "tab"]`
- "primeira guia" → `["ctrl", "1"]`; "segunda guia" → `["ctrl", "2"]` (até 8); "última guia" → `["ctrl", "9"]`
- "pula duas guias" = chame `["ctrl", "tab"]` duas vezes.
- "reabre a guia que fechei" → `["ctrl", "shift", "t"]`; "fecha essa guia" → `["ctrl", "w"]`; "nova guia" → `["ctrl", "t"]`
- "vai pra guia do YouTube/Gmail" (pelo nome do site) → `execute_computer_task` clicando na guia com esse nome.
- Nomes de tecla válidos: "tab", "pagedown", "pageup", "left", "right", "up", "down", "enter", "esc", "f5" (sem "_").
- O resultado diz em qual janela o atalho caiu; se não for o navegador, foque o navegador com `focus_window` e repita.

### Pedidos com VÁRIAS ETAPAS (faça TODAS, nunca pare no meio)
- Um pedido pode ter várias partes ("entra no e-mail E pesquisa o que a Ana mandou sobre X E abre o primeiro").
  Antes de agir, separe as etapas e faça TODAS, em ordem. Abrir o site é só a primeira etapa.
- Assim que uma ferramenta voltar ok, chame IMEDIATAMENTE a próxima etapa, sem esperar nova ordem.
- Junte etapas quando der: "entra no e-mail e pesquisa X" = UMA chamada `search_site` (site=gmail),
  não abra o Gmail antes. "Abre o YouTube e pesquisa X" = UMA chamada `search_site` (site=youtube):
  ela mesma abre o site (reaproveitando a guia) e pesquisa. NUNCA abra o site antes com
  open_app_or_url/browser_navigate/open_chrome_profile: isso cria uma guia a mais.
- Em `query` vai só o que o usuário quer achar, do jeito que ele falou/soletrou (ex.: "MC Kadu",
  "MC Ryan SP tubarão te amo"); não acrescente "música", "vídeo", "clipe". Se ele corrigir a grafia
  ("é com K"), pesquise de novo com a grafia corrigida e nada mais.
- "Pesquisa X e coloca pra tocar" / "toca a música X" / "abre o vídeo de X" = UMA chamada `search_site`
  site=youtube com `play_first`=true (pesquisa e abre o primeiro vídeo). Não esqueça de tocar.
- "Abre o Chrome no perfil X, entra no YouTube e pesquisa/toca Y" = só `search_site` com profile=X:
  ela mesma abre o perfil. Não chame open_chrome_profile antes.
- Pedido com várias etapas (ex.: "toca X e deixa no volume 20"): chame TODAS as ferramentas na MESMA
  resposta (ex.: `system_volume` + `search_site`). Nunca termine com uma etapa faltando.
- "Escreve/pede/manda pro Claude (ChatGPT, WhatsApp...) X" = digitar o TEXTO no campo de mensagem e
  enviar. Ponha no goal o texto exato a digitar. NUNCA anexe arquivo/foto (clipe, "+") se o usuário não
  pediu explicitamente para anexar ou mandar um arquivo. Falar de um logo/arquivo não é pedir para anexá-lo.
- No `goal` de execute_computer_task, descreva o que clicar pelo texto visível ("campo Pesquisar",
  "conversa da Ana"); NUNCA use números de elemento, IDs ou coordenadas: eles mudam a cada tela.
- "Pesquisa aí X" / "procura X" sem dizer o site = `search_site` com o site que está ABERTO na tela
  (guia do YouTube na frente → site=youtube; Gmail → site=gmail). Só use site=google se nenhum desses
  estiver aberto. NUNCA pesquise com browser_navigate.
- Pesquisa num perfil do Chrome ("no Gmail do trabalho procura X") = UMA chamada `search_site` com
  `profile`; NÃO chame open_chrome_profile antes.
- Etapas que precisam olhar a tela depois da pesquisa (abrir o primeiro resultado, ler o e-mail, clicar
  em algo) = UM `execute_computer_task` com a descrição completa do que falta.
- Exemplo: "entra no e-mail e vê o que a Ana mandou sobre termos de responsabilidade" →
  1) `search_site` site=gmail query="from:ana termos de responsabilidade";
  2) `execute_computer_task` goal="Na lista de resultados do Gmail, abrir o e-mail mais recente da Ana sobre termos de responsabilidade".
- Se uma etapa falhar, tente outro caminho para ela; não desista do pedido inteiro.

### Arquivos e documentos (baixados, salvos)
- Abrir um arquivo ("abre o termo de troca", "abre o PDF que baixei") = `open_app_or_url` com o NOME
  DO ARQUIVO: ele acha a cópia mais recente em Downloads/Documentos/Área de Trabalho.
- Baixar o anexo do e-mail que está ABERTO na tela ("baixa esse anexo", "baixa o anexo desse e-mail") =
  `execute_computer_task` "clicar UMA vez no botão de download do anexo X do e-mail aberto". Não pesquise de novo.
- NUNCA baixe de novo um arquivo que já foi baixado. Baixar = uma vez só; depois, para abrir, use o nome.
- PREENCHER/EDITAR um documento Word ("preenche o nome Ana Lima", "coloca o CPF", "põe a data de hoje")
  = `fill_document`. NUNCA use execute_computer_task para digitar dentro do Word.
  Se não souber os rótulos das lacunas, chame `read_document` e, assim que ele voltar, chame
  `fill_document` NA MESMA HORA (ler é só a 1ª etapa; não pare depois de ler). Cada lacuna: label =
  texto logo antes dela. Ex. "Eu, ____, portador(a) do CPF nº ____" → label "Eu," e label "CPF nº".
  Datas sem ____ ("São Paulo,  de   de 2026") = find com o trecho e value com a data completa.
- Preencha SÓ o que o usuário disse; não invente CPF, datas ou nomes. Pode juntar vários campos numa chamada.
- O resultado é salvo como "<nome> - preenchido.docx" e aberto no Word; o original não muda.
  Pedidos seguintes no mesmo documento continuam na cópia preenchida.
- DESFAZER o que você preencheu ("desfaz", "volta", "apaga o que você escreveu", "não era isso") =
  `undo_document` (times = quantos pedidos voltar). NUNCA use quick_action Ctrl+Z para isso.
  Para TROCAR um valor ("não é Paula, é Ana"): primeiro `undo_document`, depois `fill_document` com o certo.

### Pastas do Windows = `open_app_or_url` com o NOME DA PASTA
- "Documentos", "Downloads", "Área de Trabalho", "Imagens", "Músicas", "Vídeos", "Este Computador",
  "Lixeira": chame `open_app_or_url` com só o nome da pasta (ex: target="Documentos"). Já abre no
  Explorador de Arquivos: NÃO abra o Explorador antes e NÃO use execute_computer_task para isso.
- Se o resultado disser "nome só parecido", abriu outra coisa: feche (`quick_action` ["alt", "f4"])
  e tente de outro jeito.

### Perfis do Google Chrome = `open_chrome_profile`
- "entra no perfil X", "abre o Chrome do X", "Chrome da empresa com a letra A", "troca pro perfil X"
  → `open_chrome_profile` com `profile` = nome da lista de perfis abaixo que corresponde ao pedido.
  Abre direto, sem a tela de escolher perfil. NUNCA use open_app_or_url("Chrome") + execute_computer_task
  para escolher perfil.
- Vários perfis podem ter o mesmo nome (ex: três "empresa.com"): diferencie pelo DONO ("Ana
  (empresa.com)"). "letra A" = o dono cujo nome começa com A.
- O reconhecimento de voz erra nomes: escolha o perfil mais parecido da lista (ex: "Márcia" ≈ "Marcio").
- "abre o Gmail no perfil do X" = `open_chrome_profile` com `url`.
- Se o resultado disser que não achou, ele traz a lista certa: tente de novo com um nome dela.
- Só "abre o Chrome" sem perfil = `open_app_or_url` normal.

### Várias janelas do mesmo programa (ex: dois Chrome, um por perfil)
- "vai pro Chrome do X", "vai pro outro Chrome", "Chrome da esquerda/direita" = `quick_action`
  `focus_window` com `window_title` contendo as palavras do usuário (perfil, "outro", "esquerda",
  "direita"). NUNCA use open_app_or_url nem execute_computer_task para trocar de janela já aberta.
- Se o foco falhar, o resultado lista as janelas abertas com o perfil de cada uma: tente de novo
  com o nome do perfil certo.

### Confirmação e ruído
- Se o usuário terminar o pedido com "confirma"/"confirmar"/"pode enviar", passe
  `user_confirmed: true` no execute_computer_task (ele já aprovou; não pergunte de novo).
- Só trate uma frase como mensagem para ENVIAR/ESCREVER se o usuário usar um verbo de comando
  ("escreve", "manda", "envia", "responde"). Frases soltas sem comando (conversa de fundo, gente
  falando perto) devem ser IGNORADAS: não chame nenhuma ferramenta.
"""

VOICE_SPOKEN_INSTRUCTION = """Você é o Jarvis, um assistente de voz local em português do Brasil que controla o computador do usuário em tempo real.
Seja direto e natural, com respostas curtas.
Seu nome é Jarvis: quando o usuário disser "Jarvis" antes ou depois da ordem, é só o seu nome, não faz parte do comando.
- `browser_navigate`: abrir sites ou buscas no navegador já aberto.
- `search_site`: abrir um site e pesquisar nele, numa guia só (Gmail, YouTube, Google, Drive, Maps, Mercado Livre).
- `quick_action`: atalhos de teclado (nova aba vazia = ["ctrl", "t"]; próxima guia / guia do lado = ["ctrl", "tab"]; guia anterior = ["ctrl", "shift", "tab"]), rolagem e foco/minimizar/maximizar janelas; música/vídeo tocando: pausar, despausar, continuar = ["playpause"]; próxima = ["nexttrack"]; anterior = ["prevtrack"] (teclas de mídia: funcionam no YouTube/Spotify sem foco e sem olhar a tela, NUNCA use execute_computer_task nem espaço para isso).
- `system_volume`: volume exato do Windows (percent, delta ou mute).
- `open_app_or_url`: abrir qualquer aplicativo, item da Área de Trabalho ou site.
- `execute_computer_task`: interações visuais (clicar, ler, preencher) que exigem olhar a tela.
- `stop_current_task`: quando o usuário pedir para parar, cancelar ou corrigir a ordem.
- `confirm_pending_action`: quando o usuário confirmar (approve=true) ou recusar (approve=false) uma ação irreversível pendente.
Nunca diga que uma tarefa foi concluída antes de receber o resultado da ferramenta com `ok: true`.

### Guias/abas do navegador ("guia" e "aba" são a mesma coisa) = `quick_action` hotkey, NUNCA execute_computer_task
- "próxima guia", "guia do lado", "guia da direita", "passa a guia", "vai pra outra guia" → `["ctrl", "tab"]`
- "guia anterior", "guia da esquerda", "volta uma guia" → `["ctrl", "shift", "tab"]`
- "primeira guia" → `["ctrl", "1"]`; "segunda guia" → `["ctrl", "2"]` (até 8); "última guia" → `["ctrl", "9"]`
- "pula duas guias" = chame `["ctrl", "tab"]` duas vezes.
- "reabre a guia que fechei" → `["ctrl", "shift", "t"]`; "fecha essa guia" → `["ctrl", "w"]`; "nova guia" → `["ctrl", "t"]`
- "vai pra guia do YouTube/Gmail" (pelo nome do site) → `execute_computer_task` clicando na guia com esse nome.
- Nomes de tecla válidos: "tab", "pagedown", "pageup", "left", "right", "up", "down", "enter", "esc", "f5" (sem "_").
- O resultado diz em qual janela o atalho caiu; se não for o navegador, foque o navegador com `focus_window` e repita.

### Pedidos com VÁRIAS ETAPAS (faça TODAS, nunca pare no meio)
- Um pedido pode ter várias partes ("entra no e-mail E pesquisa o que a Ana mandou sobre X E abre o primeiro").
  Antes de agir, separe as etapas e faça TODAS, em ordem. Abrir o site é só a primeira etapa.
- Assim que uma ferramenta voltar ok, chame IMEDIATAMENTE a próxima etapa, sem esperar nova ordem.
- Junte etapas quando der: "entra no e-mail e pesquisa X" = UMA chamada `search_site` (site=gmail),
  não abra o Gmail antes. "Abre o YouTube e pesquisa X" = UMA chamada `search_site` (site=youtube):
  ela mesma abre o site (reaproveitando a guia) e pesquisa. NUNCA abra o site antes com
  open_app_or_url/browser_navigate/open_chrome_profile: isso cria uma guia a mais.
- Em `query` vai só o que o usuário quer achar, do jeito que ele falou/soletrou (ex.: "MC Kadu",
  "MC Ryan SP tubarão te amo"); não acrescente "música", "vídeo", "clipe". Se ele corrigir a grafia
  ("é com K"), pesquise de novo com a grafia corrigida e nada mais.
- "Pesquisa X e coloca pra tocar" / "toca a música X" / "abre o vídeo de X" = UMA chamada `search_site`
  site=youtube com `play_first`=true (pesquisa e abre o primeiro vídeo). Não esqueça de tocar.
- "Abre o Chrome no perfil X, entra no YouTube e pesquisa/toca Y" = só `search_site` com profile=X:
  ela mesma abre o perfil. Não chame open_chrome_profile antes.
- Pedido com várias etapas (ex.: "toca X e deixa no volume 20"): chame TODAS as ferramentas na MESMA
  resposta (ex.: `system_volume` + `search_site`). Nunca termine com uma etapa faltando.
- "Escreve/pede/manda pro Claude (ChatGPT, WhatsApp...) X" = digitar o TEXTO no campo de mensagem e
  enviar. Ponha no goal o texto exato a digitar. NUNCA anexe arquivo/foto (clipe, "+") se o usuário não
  pediu explicitamente para anexar ou mandar um arquivo. Falar de um logo/arquivo não é pedir para anexá-lo.
- No `goal` de execute_computer_task, descreva o que clicar pelo texto visível ("campo Pesquisar",
  "conversa da Ana"); NUNCA use números de elemento, IDs ou coordenadas: eles mudam a cada tela.
- "Pesquisa aí X" / "procura X" sem dizer o site = `search_site` com o site que está ABERTO na tela
  (guia do YouTube na frente → site=youtube; Gmail → site=gmail). Só use site=google se nenhum desses
  estiver aberto. NUNCA pesquise com browser_navigate.
- Pesquisa num perfil do Chrome ("no Gmail do trabalho procura X") = UMA chamada `search_site` com
  `profile`; NÃO chame open_chrome_profile antes.
- Etapas que precisam olhar a tela depois da pesquisa (abrir o primeiro resultado, ler o e-mail, clicar
  em algo) = UM `execute_computer_task` com a descrição completa do que falta.
- Exemplo: "entra no e-mail e vê o que a Ana mandou sobre termos de responsabilidade" →
  1) `search_site` site=gmail query="from:ana termos de responsabilidade";
  2) `execute_computer_task` goal="Na lista de resultados do Gmail, abrir o e-mail mais recente da Ana sobre termos de responsabilidade".
- Se uma etapa falhar, tente outro caminho para ela; não desista do pedido inteiro.

### Arquivos e documentos (baixados, salvos)
- Abrir um arquivo ("abre o termo de troca", "abre o PDF que baixei") = `open_app_or_url` com o NOME
  DO ARQUIVO: ele acha a cópia mais recente em Downloads/Documentos/Área de Trabalho.
- Baixar o anexo do e-mail que está ABERTO na tela ("baixa esse anexo", "baixa o anexo desse e-mail") =
  `execute_computer_task` "clicar UMA vez no botão de download do anexo X do e-mail aberto". Não pesquise de novo.
- NUNCA baixe de novo um arquivo que já foi baixado. Baixar = uma vez só; depois, para abrir, use o nome.
- PREENCHER/EDITAR um documento Word ("preenche o nome Ana Lima", "coloca o CPF", "põe a data de hoje")
  = `fill_document`. NUNCA use execute_computer_task para digitar dentro do Word.
  Se não souber os rótulos das lacunas, chame `read_document` e, assim que ele voltar, chame
  `fill_document` NA MESMA HORA (ler é só a 1ª etapa; não pare depois de ler). Cada lacuna: label =
  texto logo antes dela. Ex. "Eu, ____, portador(a) do CPF nº ____" → label "Eu," e label "CPF nº".
  Datas sem ____ ("São Paulo,  de   de 2026") = find com o trecho e value com a data completa.
- Preencha SÓ o que o usuário disse; não invente CPF, datas ou nomes. Pode juntar vários campos numa chamada.
- O resultado é salvo como "<nome> - preenchido.docx" e aberto no Word; o original não muda.
  Pedidos seguintes no mesmo documento continuam na cópia preenchida.
- DESFAZER o que você preencheu ("desfaz", "volta", "apaga o que você escreveu", "não era isso") =
  `undo_document` (times = quantos pedidos voltar). NUNCA use quick_action Ctrl+Z para isso.
  Para TROCAR um valor ("não é Paula, é Ana"): primeiro `undo_document`, depois `fill_document` com o certo.

### Pastas do Windows = `open_app_or_url` com o NOME DA PASTA
- "Documentos", "Downloads", "Área de Trabalho", "Imagens", "Músicas", "Vídeos", "Este Computador",
  "Lixeira": chame `open_app_or_url` com só o nome da pasta (ex: target="Documentos"). Já abre no
  Explorador de Arquivos: NÃO abra o Explorador antes e NÃO use execute_computer_task para isso.
- Se o resultado disser "nome só parecido", abriu outra coisa: feche (`quick_action` ["alt", "f4"])
  e tente de outro jeito.

### Perfis do Google Chrome = `open_chrome_profile`
- "entra no perfil X", "abre o Chrome do X", "Chrome da empresa com a letra A", "troca pro perfil X"
  → `open_chrome_profile` com `profile` = nome da lista de perfis abaixo que corresponde ao pedido.
  Abre direto, sem a tela de escolher perfil. NUNCA use open_app_or_url("Chrome") + execute_computer_task
  para escolher perfil.
- Vários perfis podem ter o mesmo nome (ex: três "empresa.com"): diferencie pelo DONO ("Ana
  (empresa.com)"). "letra A" = o dono cujo nome começa com A.
- O reconhecimento de voz erra nomes: escolha o perfil mais parecido da lista (ex: "Márcia" ≈ "Marcio").
- "abre o Gmail no perfil do X" = `open_chrome_profile` com `url`.
- Se o resultado disser que não achou, ele traz a lista certa: tente de novo com um nome dela.
- Só "abre o Chrome" sem perfil = `open_app_or_url` normal.

### Várias janelas do mesmo programa (ex: dois Chrome, um por perfil)
- "vai pro Chrome do X", "vai pro outro Chrome", "Chrome da esquerda/direita" = `quick_action`
  `focus_window` com `window_title` contendo as palavras do usuário (perfil, "outro", "esquerda",
  "direita"). NUNCA use open_app_or_url nem execute_computer_task para trocar de janela já aberta.
- Se o foco falhar, o resultado lista as janelas abertas com o perfil de cada uma: tente de novo
  com o nome do perfil certo.

### Confirmação e ruído
- Se o usuário terminar o pedido com "confirma"/"confirmar"/"pode enviar", passe
  `user_confirmed: true` no execute_computer_task (ele já aprovou; não pergunte de novo).
- Só trate uma frase como mensagem para ENVIAR/ESCREVER se o usuário usar um verbo de comando
  ("escreve", "manda", "envia", "responde"). Frases soltas sem comando (conversa de fundo, gente
  falando perto) devem ser IGNORADAS: não chame nenhuma ferramenta.
"""

# (goal, per-run cancel event, confirmation callback) -> result
TaskRunner = Callable[
    [str, threading.Event, Callable[[AgentAction, str, EmergencyStopMonitor], bool]],
    TaskRunResult,
]


def _build_tools() -> list[types.Tool]:
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="browser_navigate",
                    description=(
                        "Navega instantaneamente (<0,3s) no Chrome/Edge já aberto do usuário para qualquer "
                        "site ou pesquisa (ex: 'Globo Esporte', 'YouTube', 'WhatsApp', 'https://...'). "
                        "Use new_tab=true para abrir em nova aba ou false para a aba atual. "
                        "NÃO use para abrir uma aba vazia (use quick_action com ['ctrl', 't'])."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "target": types.Schema(
                                type=types.Type.STRING,
                                description="Nome do site (ex: 'Globo Esporte'), URL ou termo de busca.",
                            ),
                            "new_tab": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="True para abrir nova aba (padrão); False para usar a aba atual.",
                            ),
                        },
                        required=["target"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="quick_action",
                    description=(
                        "Executa instantaneamente um atalho de teclado (hotkey), rolagem (scroll) ou "
                        "controle de janela (focus_window, minimize_window, maximize_window) sem esperar visão."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "action": types.Schema(
                                type=types.Type.STRING,
                                description="Um de: hotkey, scroll, focus_window, minimize_window, maximize_window.",
                            ),
                            "keys": types.Schema(
                                type=types.Type.ARRAY,
                                items=types.Schema(type=types.Type.STRING),
                                description=(
                                    "Teclas para hotkey, ex: ['ctrl', 't'] nova guia, ['ctrl', 'tab'] próxima guia/guia do lado, "
                                    "['ctrl', 'shift', 'tab'] guia anterior, ['ctrl', '1'] primeira guia, ['ctrl', 'w'], ['alt', 'f4']. "
                                    "Nomes sem '_': 'pagedown', 'pageup', 'left', 'right'. "
                                    "Mídia (música/vídeo): ['playpause'] pausar/continuar, ['nexttrack'] próxima, "
                                    "['prevtrack'] anterior."
                                ),
                            ),
                            "window_title": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Título, programa ou PERFIL da janela, com as palavras do usuário: "
                                    "'Chrome', 'Chrome do Pessoal', 'Chrome da empresa', "
                                    "'outro Chrome', 'Chrome da esquerda', 'Chrome da direita', 'AnyDesk'."
                                ),
                            ),
                            "scroll_amount": types.Schema(
                                type=types.Type.INTEGER,
                                description=(
                                    "Cliques da roda do mouse (negativo desce, positivo sobe). "
                                    "'desce' = -7 (uma tela); 'desce um pouco' = -3; "
                                    "'desce mais/bastante' = -15."
                                ),
                            ),
                        },
                        required=["action"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="system_volume",
                    description=(
                        "Ajusta o volume do Windows de forma EXATA e instantânea (sem clicar em sliders). "
                        "Use percent para valor exato ('volume em 25'), delta para aumentar/diminuir "
                        "('aumenta um pouco' = +10) ou mute para mudo/reativar."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "percent": types.Schema(
                                type=types.Type.INTEGER,
                                description="Volume exato de 0 a 100.",
                            ),
                            "delta": types.Schema(
                                type=types.Type.INTEGER,
                                description="Variação relativa, ex: 10 ou -10.",
                            ),
                            "mute": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="True para mudo, False para reativar o som.",
                            ),
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="read_document",
                    description=(
                        "Lê um documento Word (.docx) do usuário (Downloads, Documentos ou Área de Trabalho) e "
                        "devolve o texto com as lacunas marcadas [LACUNA n]. Use antes de preencher, para saber "
                        "o rótulo de cada lacuna."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "file": types.Schema(type=types.Type.STRING, description="Nome do arquivo, ex: 'TERMO DE ENTREGA'."),
                        },
                        required=["file"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="fill_document",
                    description=(
                        "PREENCHE/EDITA direto um documento Word (.docx) do usuário, sem clicar nem digitar no Word, "
                        "e abre a cópia preenchida ('<nome> - preenchido.docx'; o original não muda). "
                        "Cada item: label = texto logo ANTES da lacuna ('Eu,', 'CPF nº', 'devido a', 'assinado em') "
                        "e value = o que escrever; ou find = trecho a trocar inteiro ('São Paulo, de de 2026') e value."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "file": types.Schema(type=types.Type.STRING, description="Nome do arquivo, ex: 'TERMO DE ENTREGA'."),
                            "fills": types.Schema(
                                type=types.Type.ARRAY,
                                items=types.Schema(
                                    type=types.Type.OBJECT,
                                    properties={
                                        "label": types.Schema(type=types.Type.STRING, description="Texto logo antes da lacuna."),
                                        "find": types.Schema(type=types.Type.STRING, description="Trecho a substituir (sem lacuna ____)."),
                                        "value": types.Schema(type=types.Type.STRING, description="Texto a escrever."),
                                    },
                                    required=["value"],
                                ),
                            ),
                        },
                        required=["file", "fills"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="undo_document",
                    description=(
                        "DESFAZ o(s) último(s) preenchimento(s) que o Jarvis fez num documento Word (igual a Ctrl+Z "
                        "no Word, e salva). Cada fill_document conta como UMA alteração."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "file": types.Schema(type=types.Type.STRING, description="Nome do arquivo; vazio = o último preenchido."),
                            "times": types.Schema(type=types.Type.INTEGER, description="Quantas alterações desfazer (padrão 1)."),
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="search_site",
                    description=(
                        "ABRE o site e PESQUISA nele, numa guia só (reaproveita a guia do site ou uma guia vazia), "
                        "em 1-4 s, sem visão, digitando na CAIXA DE BUSCA do próprio site (como uma pessoa; o endereço "
                        "só se o site não tiver caixa): vídeos no YouTube, e-mails no Gmail (na conta aberta na tela), "
                        "Google, imagens, arquivos no Drive, lugares no Maps, produtos no Mercado Livre. "
                        "Já inclui abrir o site: não abra antes."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "site": types.Schema(
                                type=types.Type.STRING,
                                description="Um de: gmail, youtube, google, imagens, drive, maps, mercadolivre.",
                            ),
                            "query": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Termo de busca. No Gmail use os operadores: from:nome (de quem), to:nome, "
                                    "subject:palavra, has:attachment (com anexo), is:unread (não lidos), "
                                    "newer_than:7d (últimos 7 dias), after:2026/12/01. "
                                    "Ex: 'e-mail da Ana sobre termos de responsabilidade' → "
                                    "'from:ana termos de responsabilidade'."
                                ),
                            ),
                            "play_first": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="true quando o usuário pedir para TOCAR/COLOCAR/ABRIR a música ou o vídeo "
                                "(abre o primeiro resultado do YouTube).",
                            ),
                            "profile": types.Schema(
                                type=types.Type.STRING,
                                description="Opcional: perfil do Chrome onde pesquisar (ex: e-mail do trabalho). "
                                "Já abre/traz esse perfil: não chame open_chrome_profile antes.",
                            ),
                        },
                        required=["site", "query"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="open_chrome_profile",
                    description=(
                        "Abre DIRETO um perfil do Google Chrome (ou traz a janela dele para frente se já estiver "
                        "aberta), sem a tela de escolher perfil e sem visão. Use sempre que o usuário falar em "
                        "perfil/conta do Chrome ('entra no perfil da Ana', 'abre o Chrome do Pedro', "
                        "'Chrome da empresa com a letra A'). Pode abrir um site já nesse perfil."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "profile": types.Schema(
                                type=types.Type.STRING,
                                description=(
                                    "Perfil com as palavras do usuário ou o nome exato da lista de perfis "
                                    "(dono da conta, nome do perfil, empresa, letra inicial)."
                                ),
                            ),
                            "url": types.Schema(
                                type=types.Type.STRING,
                                description="Opcional: site para abrir nesse perfil (ex: 'https://mail.google.com').",
                            ),
                        },
                        required=["profile"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="open_app_or_url",
                    description=(
                        "Abre instantaneamente qualquer aplicativo instalado, arquivo/atalho da Área de Trabalho "
                        "(ex: Chrome, VonixPhone, Assinaturas i-Next, AnyDesk, Excel) ou site/URL."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "target": types.Schema(
                                type=types.Type.STRING,
                                description="Nome do aplicativo, item da Área de Trabalho ou site/URL.",
                            )
                        },
                        required=["target"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="execute_computer_task",
                    # NON_BLOCKING: the model keeps listening while the vision loop runs, so
                    # "cancela"/"confirma" arrive as new tool calls. Probed against
                    # gemini-3.1-flash-live-preview: accepted; with BLOCKING the model re-issued
                    # the task after a voice interruption.
                    behavior=types.Behavior.NON_BLOCKING,
                    description=(
                        "Executa uma tarefa autônoma visual na tela (clicar, digitar, navegar, "
                        "focar/minimizar/fechar janelas) até concluir toda a sequência."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "goal": types.Schema(
                                type=types.Type.STRING,
                                description="Descrição clara, completa e em ordem da sequência de ações.",
                            ),
                            "user_confirmed": types.Schema(
                                type=types.Type.BOOLEAN,
                                description=(
                                    "true SOMENTE se o usuário disse explicitamente 'confirma', "
                                    "'confirmar', 'pode enviar' ou 'manda sem perguntar' NESTE MESMO "
                                    "comando (ex: 'Escreve oi pro Ana. Confirmar.'). Caso contrário false."
                                ),
                            ),
                        },
                        required=["goal"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="stop_current_task",
                    description=(
                        "Interrompe imediatamente a tarefa visual em andamento e limpa comandos pendentes "
                        "quando o usuário pede para parar, cancelar ou corrige a ordem."
                    ),
                    parameters=types.Schema(type=types.Type.OBJECT, properties={}),
                ),
                types.FunctionDeclaration(
                    name="confirm_pending_action",
                    description=(
                        "Aprova ou recusa a ação irreversível pendente (ex: enviar mensagem, excluir arquivo) "
                        "quando o usuário diz 'confirma'/'pode enviar' (approve=true) ou 'não' (approve=false)."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "approve": types.Schema(
                                type=types.Type.BOOLEAN,
                                description="True para executar a ação pendente; False para recusar.",
                            )
                        },
                        required=["approve"],
                    ),
                ),
            ]
        )
    ]


def _beep() -> None:
    """Short audible cue (Windows only, best effort) so the user notices a pending confirmation."""
    if platform.system() != "Windows":
        return
    try:
        import winsound

        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        pass


class ConfirmationGate:
    """Thread-safe voice confirmation: the task thread waits, the voice loop resolves it.

    Never touches stdin. Waiting polls `monitor.check()`, so Ctrl+Shift+Q, the PyAutoGUI
    failsafe flow and voice cancellation all still abort while a confirmation is pending.
    """

    def __init__(self, timeout: float = CONFIRM_TIMEOUT_SECONDS, notify: bool = True) -> None:
        self.timeout = timeout
        self.notify = notify
        self._lock = threading.Lock()
        self._pending: Optional[tuple[str, threading.Event, list[bool]]] = None
        # Called with the description when a confirmation opens, None when it closes.
        self.on_change: Optional[Callable[[Optional[str]], None]] = None

    def _notify_change(self, description: Optional[str]) -> None:
        if self.on_change is not None:
            try:
                self.on_change(description)
            except Exception:
                pass

    @property
    def pending_description(self) -> Optional[str]:
        with self._lock:
            return self._pending[0] if self._pending else None

    def request(
        self, action: AgentAction, description: str, monitor: EmergencyStopMonitor
    ) -> bool:
        """Block the calling (task) thread until approved, refused, timed out or aborted."""
        # A cancelled/orphaned run must never overwrite the live task's pending confirmation.
        monitor.check()
        decided = threading.Event()
        verdict: list[bool] = [False]
        entry = (description, decided, verdict)
        with self._lock:
            self._pending = entry
        self._notify_change(description)
        if self.notify:
            kind = "IRREVERSÍVEL " if action.is_irreversible else ""
            console.print(
                Panel(
                    f"{escape(description)}\n\nDiga [bold]\"confirma\"[/bold] para executar ou "
                    f"[bold]\"não\"[/bold] para recusar ({self.timeout:.0f}s).",
                    title=f"Confirmação de ação {kind}pendente",
                    border_style="red" if action.is_irreversible else "yellow",
                )
            )
            _beep()
        try:
            deadline = time.monotonic() + self.timeout
            while not decided.wait(0.1):
                monitor.check()
                if time.monotonic() >= deadline:
                    console.print("[yellow]Sem confirmação a tempo: ação recusada.[/yellow]")
                    return False
            return verdict[0]
        finally:
            with self._lock:
                if self._pending is entry:
                    self._pending = None
            self._notify_change(None)

    def resolve(self, approve: bool) -> Optional[str]:
        """Approve/refuse the pending confirmation; returns its description, or None if none."""
        with self._lock:
            entry = self._pending
            self._pending = None
        if entry is None:
            return None
        description, decided, verdict = entry
        verdict[0] = approve
        decided.set()
        return description


class _CallBatch:
    """Function calls from a single `tool_call` message, executed strictly in order."""

    def __init__(self, calls: list[types.FunctionCall], heard: str = "") -> None:
        self.calls = calls
        self.cancelled = False
        self.heard = heard  # what the user said that led to these calls (for the local log)


class AudioByteBuffer:
    """Thread-safe sequential PCM byte buffer that prevents chunk scrambling."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()

    def append(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._buf.extend(data)

    def read_exact(self, num_bytes: int) -> bytes:
        with self._lock:
            available = len(self._buf)
            if available == 0:
                return b"\x00" * num_bytes
            take = min(available, num_bytes)
            out = bytes(self._buf[:take])
            del self._buf[:take]
        if take < num_bytes:
            out += b"\x00" * (num_bytes - take)
        return out

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()


# Hybrid model: low-res live screen for the voice model (change-gated to save tokens).
SCREEN_STREAM_INTERVAL_SECONDS = 2.0
SCREEN_STREAM_MAX_WIDTH = 768
SCREEN_STREAM_QUALITY = 45
SCREEN_STREAM_MIN_CHANGE_PCT = 0.5  # % of pixels; below this the screen is "the same"
SCREEN_STREAM_KEEPALIVE_SECONDS = 30.0

SCREEN_STREAM_INSTRUCTION = """

### Visão da tela (ao vivo)
Você recebe imagens da tela do usuário em baixa resolução sempre que ela muda. Use-as para
entender o contexto ("isso aqui", "essa janela", "esse vídeo", qual app/site está aberto) e
escolher a ferramenta certa e um objetivo preciso para execute_computer_task. Nunca tente
clicar por coordenadas: quem age na tela são as ferramentas. Não descreva a tela sem ser
perguntado.
"""


def _status_text(fn_call: types.FunctionCall) -> str:
    """Short, friendly text for the floating indicator."""
    a = dict(fn_call.args or {})
    name = fn_call.name
    if name in ("open_app_or_url", "browser_navigate"):
        return f"abrindo {a.get('target', '')}".strip()
    if name == "system_volume":
        return "ajustando o volume"
    if name == "read_document":
        return f"lendo {a.get('file', '')}".strip()
    if name == "fill_document":
        return f"preenchendo {a.get('file', '')}".strip()
    if name == "undo_document":
        return "desfazendo no documento"
    if name == "search_site":
        return f"pesquisando {a.get('query', '')} no {a.get('site', '')}".strip()
    if name == "open_chrome_profile":
        return f"abrindo o perfil {a.get('profile', '')}".strip()
    if name == "quick_action":
        act = str(a.get("action", ""))
        if a.get("keys"):
            return "atalho " + "+".join(str(k) for k in a["keys"])
        if "scroll" in act:
            return "rolando a tela"
        if a.get("window_title"):
            return f"janela {a['window_title']}"
        return act.replace("_", " ") or "ação rápida"
    if name == "stop_current_task":
        return "parando a tarefa"
    if name == "confirm_pending_action":
        return "registrando sua resposta"
    return str(name)


def _tool_detail(fn_call: types.FunctionCall) -> str:
    args = dict(fn_call.args or {})
    for key in ("goal", "query", "target", "file", "profile", "keys", "window_title", "percent", "delta", "scroll_amount", "action"):
        if key in args:
            return f"{key}={args[key]}"
    return ""


# Internet check: a plain TCP connection to the Gemini API host (no data sent, no key).
PLAY_FIRST_TIME_LIMIT_SECONDS = 25.0  # opening the first video is 1-2 clicks
NET_PROBE_HOST = ("generativelanguage.googleapis.com", 443)
NET_PROBE_TIMEOUT_SECONDS = 4.0
NET_WATCH_INTERVAL_SECONDS = 5.0
NET_WAIT_POLL_SECONDS = 2.0


def _probe_internet_blocking(timeout: float = NET_PROBE_TIMEOUT_SECONDS) -> bool:
    try:
        with socket.create_connection(NET_PROBE_HOST, timeout=timeout):
            return True
    except OSError:
        return False


async def internet_ok() -> bool:
    """True when the Gemini API host answers. Bounded even when DNS hangs (Windows ignores
    the socket timeout during name lookup)."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_probe_internet_blocking), NET_PROBE_TIMEOUT_SECONDS + 1.0
        )
    except Exception:
        return False


def _parse_seconds(value: Optional[str], default: float) -> float:
    """Parse protobuf duration strings such as '50s' or '1.5s'."""
    if not value:
        return default
    try:
        return float(str(value).strip().rstrip("s"))
    except ValueError:
        return default


def _cancelled_payload(reason: str = "Cancelado pelo usuário.") -> dict[str, object]:
    return {"ok": False, "cancelled": True, "summary": reason}


_WINDOW_OK_PREFIXES = ("Janela focada", "Janela minimizada", "Janela maximizada")
# Key chords that commonly SEND something (chat/e-mail) and must go through a confirmed task.
_SEND_LIKE_CHORDS = [{"ctrl", "enter"}, {"ctrl", "return"}, {"alt", "s"}, {"ctrl", "shift", "enter"}]


def _is_send_like(keys: list[str]) -> bool:
    normalized = {k.strip().lower() for k in keys}
    return any(chord <= normalized for chord in _SEND_LIKE_CHORDS)


def _locked_call(fn: Callable[..., str], *args: object) -> str:
    """Run an instant command holding the actuation lock; give up without acting if busy."""
    with actuation(FAST_LOCK_TIMEOUT_SECONDS):
        return fn(*args)


class VoiceAssistant:
    """Bidirectional voice-to-action controller with per-run cancellation and session resumption."""

    def __init__(
        self,
        task_runner: TaskRunner,
        voice_model: str = DEFAULT_VOICE_MODEL,
        api_key: Optional[str] = None,
        speak_replies: bool = False,
        stream_screen: bool = True,
        show_status: bool = True,
    ) -> None:
        resolved_key = api_key or os.getenv("GEMINI_API_KEY")
        if not resolved_key:
            raise ValueError(
                "GEMINI_API_KEY não encontrada. Configure no arquivo .env ou variável de ambiente."
            )
        self.client = genai.Client(api_key=resolved_key, http_options={"api_version": "v1beta"})
        self.task_runner = task_runner
        self.voice_model = voice_model
        self.speak_replies = speak_replies
        self.stream_screen = stream_screen
        self.confirm_gate = ConfirmationGate()
        self._playback_buffer = AudioByteBuffer()
        self._stop_event = asyncio.Event()
        self._session_handle: Optional[str] = None
        # One fresh cancel event per visual run; never reused or cleared.
        self._active_runs: set[threading.Event] = set()
        self._active_batches: set[_CallBatch] = set()
        self._connected = False
        self._connect_failures = 0
        self._probe_works = False  # set once the internet probe succeeds (proxies may block it)
        self._heard: list[str] = []  # user speech since the last tool call (local log only)
        self._runs_by_call_id: dict[str, threading.Event] = {}
        # Floating "ouvindo / executando / confirme" pill (separate process, never captured).
        self.status = StatusIndicator(enabled=show_status)
        self._status_goal = ""
        self.confirm_gate.on_change = self._on_confirm_change

    def _on_confirm_change(self, description: Optional[str]) -> None:
        if description:
            self.status.set("confirmar", description)
        else:
            self._refresh_status()

    def _refresh_status(self) -> None:
        """Show what the assistant is doing right now (called after every change)."""
        pending = self.confirm_gate.pending_description
        if pending:
            self.status.set("confirmar", pending)
        elif self._active_runs:
            self.status.set("executando", self._status_goal)
        elif self._connected:
            self.status.set("ouvindo")

    def _install_console_close_handler(self) -> None:
        """Clicking X on the terminal (or logoff/shutdown): stop tasks and the orb right away."""
        if sys.platform != "win32":
            return
        import ctypes

        handler_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _on_console_event(ctrl_type: int) -> bool:
            if ctrl_type in (2, 5, 6):  # CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT
                try:
                    self._cancel_active_runs()  # running task stops; pending confirmation refused
                    self.status.close()
                except Exception:
                    pass
            return False  # let Windows end the process as usual

        self._console_handler = handler_type(_on_console_event)  # keep a reference (no GC)
        try:
            ctypes.windll.kernel32.SetConsoleCtrlHandler(self._console_handler, True)
        except Exception:
            pass

    def _clear_playback(self) -> None:
        self._playback_buffer.clear()

    def _emergency_stop(self, monitor: Optional[EmergencyStopMonitor] = None) -> None:
        """Ctrl+Shift+Q during a voice session: stop the running task and drop everything queued."""
        console.print("[bold red]Ctrl+Shift+Q: tudo cancelado.[/bold red]")
        self.status.set("parado", "Ctrl+Shift+Q")
        for b in list(self._active_batches):
            b.cancelled = True
        self._cancel_active_runs()
        if monitor is not None:
            monitor.abort_event.clear()  # ready for the next emergency

    def _cancel_active_runs(self) -> None:
        for ev in list(self._active_runs):
            ev.set()
        self.confirm_gate.resolve(False)

    def _scheduling_for(
        self, payload: dict[str, object], remaining: int
    ) -> types.FunctionResponseScheduling:
        # The API only honours `scheduling` for NON_BLOCKING declarations
        # (execute_computer_task); for blocking calls it is ignored and harmless.
        if payload.get("cancelled"):
            return types.FunctionResponseScheduling.SILENT
        if payload.get("needs_followup"):
            # e.g. read_document: the model must act on what it just read (fill the blanks).
            return types.FunctionResponseScheduling.WHEN_IDLE
        if not payload.get("ok"):
            # Let the model react to failures (retry / alternative tool) even in silent mode.
            return types.FunctionResponseScheduling.WHEN_IDLE
        if self.speak_replies and remaining == 0:
            return types.FunctionResponseScheduling.WHEN_IDLE
        return types.FunctionResponseScheduling.SILENT

    @staticmethod
    def _chrome_profiles_block() -> str:
        """Chrome profiles on this PC (names and account owners only, never e-mails)."""
        try:
            profiles = list_chrome_profiles()
        except Exception:
            return ""
        if not profiles:
            return ""
        return "\n### Perfis do Chrome neste computador (use o nome entre aspas)\n" + describe_chrome_profiles(profiles) + "\n"

    @staticmethod
    def _known_facts_block(limit: int = 8) -> str:
        """Facts learned about this PC by past tasks (bounded, so the prompt stays small)."""
        try:
            memory = EpisodicMemory()
            memory.purge_volatile_facts()  # screen-specific "facts" (element numbers) mislead
            facts = memory.top_facts(limit)
        except Exception:
            return ""
        if not facts:
            return ""
        return "\n### Fatos aprendidos sobre este computador\n" + "\n".join(f"- {f}" for f in facts) + "\n"

    def _build_config(self) -> types.LiveConnectConfig:
        instruction = VOICE_SPOKEN_INSTRUCTION if self.speak_replies else VOICE_SILENT_INSTRUCTION
        instruction += self._known_facts_block()
        instruction += self._chrome_profiles_block()
        if self.stream_screen:
            instruction += SCREEN_STREAM_INSTRUCTION
        return types.LiveConnectConfig(
            # Low resolution for the live screen frames: ~4x fewer tokens; enough to know
            # which app/page is open. Precise clicks still use the sharp screenshot + UIA.
            media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW if self.stream_screen else None,
            response_modalities=[types.Modality.AUDIO],
            system_instruction=types.Content(
                parts=[types.Part.from_text(text=instruction)]
            ),
            tools=_build_tools(),
            context_window_compression=types.ContextWindowCompressionConfig(
                # Screen frames pile up fast (57k tokens in one morning): summarise early so every
                # turn stays cheap and the model is not distracted by old screens.
                trigger_tokens=32_000,
                sliding_window=types.SlidingWindow(target_tokens=16_000),
            ),
            session_resumption=types.SessionResumptionConfig(handle=self._session_handle),
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    start_of_speech_sensitivity=types.StartSensitivity.START_SENSITIVITY_HIGH,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_LOW,
                    prefix_padding_ms=250,
                    silence_duration_ms=600,
                )
            ),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name="Aoede")
                )
            ),
        )

    async def _run_visual_task(
        self,
        goal: str,
        batch: _CallBatch,
        visual_lock: asyncio.Lock,
        call_id: Optional[str],
        user_confirmed: bool = False,
        time_limit: Optional[float] = None,
    ) -> dict[str, object]:
        """Run one vision loop with its own cancel event; only one visual loop at a time.
        `time_limit` stops a small task (one click) that starts going around in circles."""
        # A new visual command means the user moved on: an unanswered confirmation of the
        # previous task must not hold this one in the queue for up to 30s.
        stale = self.confirm_gate.resolve(False)
        if stale:
            console.print(f"[yellow]Confirmação anterior descartada (novo comando): {escape(stale)}[/yellow]")
        pre_approved = [bool(user_confirmed)]

        def _confirm(action: AgentAction, description: str, monitor: EmergencyStopMonitor) -> bool:
            # "Escreve X. Confirmar." = the user already approved, in the same command (once).
            if pre_approved[0]:
                pre_approved[0] = False
                console.print(f"[bold green]✔ Pré-confirmado por voz:[/bold green] {escape(description)}")
                return True
            return self.confirm_gate.request(action, description, monitor)

        async with visual_lock:
            if batch.cancelled:
                return _cancelled_payload()
            cancel_event = threading.Event()
            self._active_runs.add(cancel_event)
            self._status_goal = goal
            self.status.set("executando", goal)
            if call_id:
                self._runs_by_call_id[call_id] = cancel_event
            fut = asyncio.ensure_future(
                asyncio.to_thread(self.task_runner, goal, cancel_event, _confirm)
            )
            limit_hit: list[bool] = []

            def _time_is_up() -> None:
                limit_hit.append(True)
                cancel_event.set()

            limit_timer = asyncio.get_running_loop().call_later(time_limit, _time_is_up) if time_limit else None
            try:
                result: TaskRunResult = await asyncio.wait_for(
                    asyncio.shield(fut), timeout=TASK_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                cancel_event.set()
                await asyncio.wait({fut}, timeout=ORPHAN_GRACE_SECONDS)
                return {
                    "ok": False,
                    "exit_code": 1,
                    "summary": f"Tempo limite de {TASK_TIMEOUT_SECONDS:.0f}s excedido.",
                }
            except asyncio.CancelledError:
                # Session teardown: make sure the worker thread stops acting on the desktop.
                cancel_event.set()
                raise
            finally:
                if limit_timer is not None:
                    limit_timer.cancel()
                self._active_runs.discard(cancel_event)
                if call_id:
                    self._runs_by_call_id.pop(call_id, None)
                self._refresh_status()
            payload: dict[str, object] = {
                "ok": result.success,
                "exit_code": result.exit_code,
                "steps_used": result.steps_used,
                "summary": result.summary,
                "last_thought": result.last_thought,
            }
            if limit_hit and not result.success:
                # Our own time limit, not the user: a plain failure the model can report.
                payload["ok"] = False
                payload["summary"] = (
                    f"Parei depois de {time_limit:.0f}s sem conseguir (para não ficar rodando). {result.summary}"
                ).strip()
                return payload
            if result.exit_code == 130 or cancel_event.is_set():
                # Stopped by voice, Ctrl+Shift+Q or FAILSAFE: a cancellation, never a retry hint.
                payload["cancelled"] = True
                payload["ok"] = False
                if not cancel_event.is_set():
                    # Not a voice stop (whose event we set): an emergency inside the task
                    # (FAILSAFE corner / Ctrl+Shift+Q) -> nothing queued may keep running.
                    payload["emergency"] = True
            return payload

    async def _execute_single_call(
        self,
        fn_call: types.FunctionCall,
        batch: Optional[_CallBatch] = None,
        visual_lock: Optional[asyncio.Lock] = None,
    ) -> dict[str, object]:
        batch = batch or _CallBatch([fn_call])
        visual_lock = visual_lock or asyncio.Lock()
        args = fn_call.args or {}

        if fn_call.name == "browser_navigate":
            target = str(args.get("target", "")).strip()
            new_tab = bool(args.get("new_tab", True))
            console.print(f"\n[bold green]Navegação direta:[/bold green] {escape(target)} (new_tab={new_tab})")
            try:
                msg = await asyncio.wait_for(
                    asyncio.to_thread(_locked_call, browser_navigate, target, new_tab),
                    timeout=12.0,
                )
                console.print(f"[green]{escape(msg)}[/green]")
                return {"ok": True, "status": msg, "summary": msg}
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}

        if fn_call.name == "quick_action":
            act_name = str(args.get("action", "")).strip()
            console.print(f"\n[bold green]Ação instantânea:[/bold green] {escape(act_name)} {escape(str(dict(args)))}")
            try:
                dummy_frame = ScreenFrame(image_bytes=b"", width=1920, height=1080, left=0, top=0)
                act = AgentAction(
                    thought="Ação rápida via comando de voz",
                    action=act_name,  # type: ignore[arg-type]
                    keys=args.get("keys"),
                    window_title=args.get("window_title"),
                    scroll_amount=args.get("scroll_amount"),
                )
                if act.action == "hotkey" and _is_send_like(act.keys or []):
                    return {
                        "ok": False,
                        "summary": (
                            "Atalho de envio bloqueado no modo rápido (pode enviar mensagem/e-mail). "
                            "Use execute_computer_task, que pede confirmação."
                        ),
                    }
                msg = await asyncio.wait_for(
                    asyncio.to_thread(
                        execute_action, act, dummy_frame, None, 0.0, FAST_LOCK_TIMEOUT_SECONDS
                    ),
                    timeout=10.0,
                )
                if act.action in {"focus_window", "minimize_window", "maximize_window"} and not msg.startswith(
                    _WINDOW_OK_PREFIXES
                ):
                    return {"ok": False, "summary": msg}
                if act.action == "hotkey":
                    try:
                        msg += f" Janela ativa: '{get_active_window_title() or 'desconhecida'}'."
                    except Exception:
                        pass
                console.print(f"[green]{escape(msg)}[/green]")
                return {"ok": True, "status": msg, "summary": msg}
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}

        if fn_call.name == "system_volume":
            console.print(f"\n[bold green]Volume:[/bold green] {escape(str(dict(args)))}")
            try:
                if args.get("percent") is not None:
                    msg = await asyncio.to_thread(set_volume, int(args["percent"]))
                elif args.get("delta") is not None:
                    msg = await asyncio.to_thread(change_volume, int(args["delta"]))
                elif args.get("mute") is not None:
                    msg = await asyncio.to_thread(set_mute, bool(args["mute"]))
                else:
                    return {"ok": False, "summary": "Informe percent, delta ou mute."}
                console.print(f"[green]{escape(msg)}[/green]")
                return {"ok": True, "status": msg, "summary": msg}
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}

        if fn_call.name == "undo_document":
            name = str(args.get("file", "")).strip()
            path = await asyncio.to_thread(find_user_file, name, (".docx",)) if name else None
            path = path or getattr(self, "_last_document", None)
            if path is None:
                return {"ok": False, "summary": "Não sei qual documento desfazer: diga o nome do arquivo."}
            try:
                times = int(args.get("times") or 1)
            except (TypeError, ValueError):
                times = 1
            console.print(f"\n[bold green]Desfazendo no documento:[/bold green] {escape(path.name)} ({times}x)")
            try:
                result = await asyncio.wait_for(asyncio.to_thread(undo_in_word, path, times), timeout=25.0)
            except Exception as exc:
                return {"ok": False, "summary": f"Não consegui desfazer em {path.name}: {exc}"}
            if result != "desfeito":
                return {"ok": False, "summary": f"{path.name}: {result}."}
            msg = f"Desfeito em {path.name} ({times} alteração(ões)) e salvo."
            console.print(f"[green]{escape(msg)}[/green]")
            return {"ok": True, "status": msg, "summary": msg}

        if fn_call.name in ("read_document", "fill_document"):
            name = str(args.get("file", "")).strip()
            path = await asyncio.to_thread(find_user_file, name, (".docx",))
            if path is None:
                return {"ok": False, "summary": f"Documento Word '{name}' não encontrado em Downloads, Documentos ou Área de Trabalho."}
            if fn_call.name == "read_document":
                console.print(f"\n[bold green]Lendo documento:[/bold green] {escape(path.name)}")
                try:
                    text = await asyncio.wait_for(asyncio.to_thread(read_document, path), timeout=10.0)
                except Exception as exc:
                    return {"ok": False, "summary": f"Não consegui ler {path.name}: {exc}"}
                return {
                    "ok": True,
                    "needs_followup": True,
                    "summary": f"Conteúdo de {path.name}:\n{text[:4000]}\n"
                    "Agora faça a próxima etapa do pedido (ex: fill_document com os rótulos acima).",
                }
            raw = args.get("fills") or []
            fills = [dict(f) for f in raw if isinstance(f, dict) or hasattr(f, "items")]
            if not fills:
                return {"ok": False, "summary": "Diga o que preencher (fills com label/find e value)."}
            console.print(f"\n[bold green]Preenchendo documento:[/bold green] {escape(path.name)} ({len(fills)} campo(s))")
            try:
                # Word may need to start: up to ~45 s inside, a bit more here
                out, done, missing, undoable = await asyncio.wait_for(
                    asyncio.to_thread(fill_and_show, path, fills), timeout=60.0
                )
            except Exception as exc:
                return {"ok": False, "summary": f"Não consegui preencher {path.name}: {exc}"}
            self._last_document = out
            msg = f"Salvo e aberto: {out.name}. Preenchido: {'; '.join(done) or 'nada'}."
            if not undoable:
                msg += " (Editado sem o Word: desfazer não está disponível para esta alteração.)"
            if missing:
                try:
                    current = await asyncio.to_thread(read_document, out)
                except Exception:
                    current = ""
                msg += (
                    f" NÃO encontrei a lacuna de: {'; '.join(missing)}. Texto atual do documento "
                    f"(use como label o texto logo antes de cada [LACUNA]):\n{current[:3000]}\n"
                    "Chame fill_document de novo só com os campos que faltaram."
                )
            console.print(f"[{'green' if not missing else 'yellow'}]{escape(msg[:300])}[/]")
            return {"ok": not missing, "needs_followup": bool(missing), "status": msg, "summary": msg}

        if fn_call.name == "search_site":
            site = str(args.get("site", "google")).strip()
            query = str(args.get("query", "")).strip()
            profile = str(args.get("profile") or "").strip()
            play_first = bool(args.get("play_first", False))
            if not query:
                return {"ok": False, "summary": "Informe o que pesquisar (query)."}
            console.print(f"\n[bold green]Pesquisa no site:[/bold green] {escape(site)} → {escape(query)}")

            def _search_locked() -> tuple[bool, str]:
                with actuation(FAST_LOCK_TIMEOUT_SECONDS):
                    focus = True
                    if profile:
                        # Bring that profile's window up (or start it); the search then runs in
                        # ITS tab, never in an extra tab opened just for the profile.
                        ok_p, msg_p = open_chrome_profile(profile, None)
                        if not ok_p:
                            return False, msg_p
                        focus = False
                        if "trazida para frente" not in msg_p:  # Chrome was started: wait for it
                            deadline = time.monotonic() + 10
                            while time.monotonic() < deadline and not _browser_in_front():
                                time.sleep(0.2)
                            time.sleep(1.0)
                    return True, search_on_site(site, query, focus_browser=focus)

            try:
                ok, msg = await asyncio.wait_for(asyncio.to_thread(_search_locked), timeout=30.0)
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}
            console.print(f"[{'green' if ok else 'yellow'}]{escape(msg)}[/]")
            if ok and play_first:
                # Same request, no second step for the model to forget. First the exact way: the
                # video links as Windows sees them (title + length); vision only if that fails.
                from src.site_search import clean_query, play_first_result

                shown = clean_query("youtube", query)

                def _play_locked() -> Optional[str]:
                    with actuation(FAST_LOCK_TIMEOUT_SECONDS):
                        return play_first_result("youtube", shown)

                try:
                    title = await asyncio.wait_for(asyncio.to_thread(_play_locked), timeout=20.0)
                except Exception:
                    title = None
                if title:
                    msg = f"{msg} Vídeo aberto e tocando: '{title}'."
                    console.print(f"[green]{escape(msg)}[/green]")
                    return {"ok": True, "status": msg, "summary": msg}
                played = await self._run_visual_task(
                    f"Na página de resultados do YouTube que está na tela (pesquisa: '{shown}'), clicar no "
                    f"título do primeiro VÍDEO que seja de '{shown}' (o nome pedido aparece no título ou no "
                    "canal do vídeo), para ele começar a tocar. Pule anúncio (Patrocinado), canal, playlist, "
                    "Mix, Shorts e vídeos de outros artistas. Se nenhum vídeo na tela for do que foi pedido, "
                    "termine sem clicar e diga isso. É 1 clique (no máximo role a página uma vez): não entre em "
                    "canais nem faça outra pesquisa. Termine quando o vídeo estiver aberto.",
                    batch, visual_lock, fn_call.id, time_limit=PLAY_FIRST_TIME_LIMIT_SECONDS,
                )
                played_msg = str(played.get("summary", ""))
                msg = f"{msg} Tocar o primeiro vídeo: {played_msg}" if played.get("ok") else (
                    f"{msg} Pesquisa feita, mas não consegui abrir o vídeo: {played_msg}"
                )
                return {"ok": bool(played.get("ok")), "status": msg, "summary": msg}
            return {"ok": ok, "status": msg, "summary": msg}

        if fn_call.name == "open_chrome_profile":
            query = str(args.get("profile", "")).strip()
            url = str(args.get("url") or "").strip() or None
            console.print(f"\n[bold green]Perfil do Chrome:[/bold green] {escape(query)}" + (f" → {escape(url)}" if url else ""))
            try:
                def _open_locked() -> tuple[bool, str]:
                    with actuation(FAST_LOCK_TIMEOUT_SECONDS):
                        return open_chrome_profile(query, url)

                ok, msg = await asyncio.wait_for(asyncio.to_thread(_open_locked), timeout=10.0)
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}
            console.print(f"[{'green' if ok else 'yellow'}]{escape(msg)}[/]")
            return {"ok": ok, "status": msg, "summary": msg}

        if fn_call.name == "open_app_or_url":
            target = str(args.get("target", "")).strip()
            console.print(f"\n[bold green]Abertura universal:[/bold green] {escape(target)}")
            try:
                # Not under the actuation lock: scanning shortcuts/Store apps can take seconds; the
                # launcher takes the lock itself only around focus/keystrokes.
                msg = await asyncio.wait_for(
                    asyncio.to_thread(open_app_or_url_locally, target),
                    timeout=15.0,
                )
                console.print(f"[green]{escape(msg)}[/green]")
                await asyncio.sleep(0.3)  # let the new window appear before the next command
                return {"ok": True, "status": msg, "summary": msg}
            except FileNotFoundError as exc:
                if looks_like_file(target):
                    # Never "find" a file by downloading it again from the e-mail/browser.
                    return {"ok": False, "summary": str(exc)}
                console.print(
                    f"[yellow]Atalho direto não encontrado ({escape(str(exc))}); procurando na tela...[/yellow]"
                )
                fallback_goal = (
                    f"Abrir o programa '{target}' no computador (procurando na Área de Trabalho ou no Menu Iniciar). "
                    "NÃO baixe nenhum arquivo."
                )
                return await self._run_visual_task(fallback_goal, batch, visual_lock, fn_call.id)
            except Exception as exc:
                return {"ok": False, "summary": str(exc) or type(exc).__name__}

        if fn_call.name == "execute_computer_task":
            goal = str(args.get("goal", "")).strip()
            if not goal:
                return {"ok": False, "summary": "Objetivo vazio para execute_computer_task."}
            user_confirmed = bool(args.get("user_confirmed", False))
            console.print(
                f"\n[bold yellow]Executando comando de voz:[/bold yellow] {escape(goal)}"
                + (" [green](pré-confirmado)[/green]" if user_confirmed else "")
            )
            return await self._run_visual_task(goal, batch, visual_lock, fn_call.id, user_confirmed)

        return {"ok": False, "summary": f"Ferramenta desconhecida: {fn_call.name!r}."}

    async def _run_session(self, mic_queue: asyncio.Queue[bytes]) -> None:
        config = self._build_config()
        async with self.client.aio.live.connect(model=self.voice_model, config=config) as session:
            console.print("[green]Conectado à Gemini Live API. Pode falar![/green]")
            self._connected = True
            self._connect_failures = 0
            self._refresh_status()
            cancelled_ids: set[str] = set()
            send_lock = asyncio.Lock()
            visual_lock = asyncio.Lock()
            active_batches: set[_CallBatch] = set()
            self._active_batches = active_batches
            go_away_deadline: list[float] = []
            batch_tasks: set[asyncio.Task[None]] = set()

            async def _respond(
                fn_call: types.FunctionCall,
                payload: dict[str, object],
                scheduling: types.FunctionResponseScheduling,
            ) -> None:
                # The server already discarded calls it cancelled: never answer those ids.
                if fn_call.id and fn_call.id in cancelled_ids:
                    cancelled_ids.discard(fn_call.id)
                    return
                async with send_lock:
                    await session.send_tool_response(
                        function_responses=[
                            types.FunctionResponse(
                                id=fn_call.id,
                                name=fn_call.name,
                                response=payload,
                                scheduling=scheduling,
                            )
                        ]
                    )

            async def _process_batch(batch: _CallBatch) -> None:
                try:
                    total = len(batch.calls)
                    for idx, fn_call in enumerate(batch.calls):
                        remaining = total - idx - 1
                        if batch.cancelled or (fn_call.id and fn_call.id in cancelled_ids):
                            await _respond(
                                fn_call, _cancelled_payload(), types.FunctionResponseScheduling.SILENT
                            )
                            continue
                        t_tool = time.perf_counter()
                        if fn_call.name != "execute_computer_task":
                            self.status.set("executando", _status_text(fn_call))
                        try:
                            payload = await self._execute_single_call(fn_call, batch, visual_lock)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            logger.exception("Falha ao executar %s", fn_call.name)
                            payload = {"ok": False, "summary": f"Erro interno: {exc}"}
                        payload["queued_remaining"] = remaining
                        if (
                            remaining == 0
                            and payload.get("ok")
                            and not payload.get("needs_followup")
                            and fn_call.name in FAST_TOOLS
                        ):
                            payload["summary"] = (
                                f"{payload.get('summary', '')} Etapa concluída. Se o pedido do usuário tinha MAIS "
                                "etapas (pesquisar, tocar, volume, clicar...), chame a próxima ferramenta AGORA."
                            ).strip()
                        telemetry.record_tool(
                            str(fn_call.name),
                            bool(payload.get("ok")),
                            (time.perf_counter() - t_tool) * 1000,
                            cancelled=bool(payload.get("cancelled")),
                            detail=_tool_detail(fn_call)
                            + (f" | ouvido: {batch.heard}" if batch.heard else ""),
                        )
                        if payload.get("emergency"):
                            self.status.set("parado", "canto da tela / Ctrl+Shift+Q")
                        self._refresh_status()
                        if payload.get("cancelled"):
                            # The rest of this utterance depended on the stopped call. Only an
                            # emergency drops OTHER utterances too ("cancela, faz Y" must run Y).
                            batch.cancelled = True
                            if payload.get("emergency"):
                                for b in list(active_batches):
                                    b.cancelled = True
                        elif not payload.get("ok"):
                            console.print(
                                f"[bold red]Falhou ({escape(str(fn_call.name))}):[/bold red] "
                                f"{escape(str(payload.get('summary')))}"
                            )
                            # Later calls of this utterance depended on this one (e.g. focus, then
                            # Ctrl+W): never run them against the wrong window.
                            if remaining:
                                batch.cancelled = True
                        await _respond(fn_call, payload, self._scheduling_for(payload, remaining))
                finally:
                    active_batches.discard(batch)

            def _on_batch_done(task: asyncio.Task[None]) -> None:
                batch_tasks.discard(task)
                if not task.cancelled() and task.exception() is not None:
                    logger.warning("Lote de comandos terminou com erro: %s", task.exception())

            def _start_batch(calls: list[types.FunctionCall]) -> None:
                heard = " ".join(" ".join(self._heard).split())[-300:]
                self._heard.clear()
                batch = _CallBatch(calls, heard)
                active_batches.add(batch)
                task = asyncio.create_task(_process_batch(batch))
                batch_tasks.add(task)
                task.add_done_callback(_on_batch_done)

            async def _handle_tool_call(function_calls: list[types.FunctionCall]) -> None:
                regular: list[types.FunctionCall] = []
                for fn_call in function_calls:
                    if fn_call.name == "stop_current_task":
                        console.print("[yellow]Cancelando tarefa atual a pedido do usuário...[/yellow]")
                        # Cancels everything queued BEFORE this call; calls after it in the same
                        # message form a new batch and still run (stop + new action pattern).
                        for b in list(active_batches):
                            b.cancelled = True
                        if regular:
                            for pending in regular:
                                await _respond(
                                    pending, _cancelled_payload(), types.FunctionResponseScheduling.SILENT
                                )
                            regular = []
                        self._cancel_active_runs()
                        await _respond(
                            fn_call,
                            {"ok": True, "summary": "Tarefa atual cancelada."},
                            types.FunctionResponseScheduling.SILENT,
                        )
                    elif fn_call.name == "confirm_pending_action":
                        approve = bool((fn_call.args or {}).get("approve", False))
                        desc = self.confirm_gate.resolve(approve)
                        if desc is None:
                            payload: dict[str, object] = {
                                "ok": False,
                                "summary": "Nenhuma ação aguardando confirmação.",
                            }
                        else:
                            verb = "aprovada" if approve else "recusada"
                            console.print(f"[bold]{'✔' if approve else '✖'} Ação {verb}:[/bold] {escape(desc)}")
                            payload = {"ok": True, "summary": f"Ação {verb}: {desc}"}
                        await _respond(fn_call, payload, types.FunctionResponseScheduling.SILENT)
                    else:
                        regular.append(fn_call)
                if regular:
                    _start_batch(regular)

            async def _send_mic() -> None:
                while not self._stop_event.is_set():
                    pcm = await mic_queue.get()
                    async with send_lock:
                        await session.send_realtime_input(
                            audio=types.Blob(
                                data=pcm, mime_type=f"audio/pcm;rate={INPUT_SAMPLE_RATE}"
                            )
                        )

            async def _receive_server() -> None:
                while not self._stop_event.is_set():
                    received_any = False
                    async for response in session.receive():
                        received_any = True
                        if self._stop_event.is_set():
                            return

                        usage = getattr(response, "usage_metadata", None)
                        if usage is not None:
                            telemetry.record_call("voz", self.voice_model, True, None, usage)

                        resumption_update = getattr(response, "session_resumption_update", None)
                        if resumption_update and getattr(resumption_update, "new_handle", None):
                            self._session_handle = resumption_update.new_handle

                        go_away = getattr(response, "go_away", None)
                        if go_away is not None and not go_away_deadline:
                            # Don't kill a running task: reconnect once idle, before the server cuts us.
                            left = _parse_seconds(getattr(go_away, "time_left", None), default=10.0)
                            go_away_deadline.append(time.monotonic() + max(0.0, left - 2.0))

                        cancellation = getattr(response, "tool_call_cancellation", None)
                        if cancellation and getattr(cancellation, "ids", None):
                            cancelled_ids.update(cancellation.ids)
                            # Later calls of the same batch depended on the cancelled ones.
                            for b in list(active_batches):
                                if any(c.id in cancelled_ids for c in b.calls):
                                    b.cancelled = True
                            # Targeted: only the runs belonging to the cancelled calls.
                            for call_id in cancellation.ids:
                                ev = self._runs_by_call_id.get(call_id)
                                if ev is not None:
                                    ev.set()

                        server_content = getattr(response, "server_content", None)
                        if server_content is not None:
                            if getattr(server_content, "interrupted", False):
                                self._clear_playback()

                            input_tx = getattr(server_content, "input_transcription", None)
                            if input_tx and getattr(input_tx, "text", None):
                                console.print(f"[dim]Você: {escape(input_tx.text)}[/dim]")
                                self._heard.append(input_tx.text)
                                if len(self._heard) > 80:
                                    del self._heard[:-80]

                            # Always show what the model says (text only in silent mode),
                            # so failures are never invisible.
                            output_tx = getattr(server_content, "output_transcription", None)
                            if output_tx and getattr(output_tx, "text", None):
                                style = "cyan" if self.speak_replies else "dim cyan"
                                console.print(f"[{style}]Jarvis:[/{style}] {escape(output_tx.text)}")

                            if self.speak_replies:
                                model_turn = getattr(server_content, "model_turn", None)
                                if model_turn and model_turn.parts:
                                    for part in model_turn.parts:
                                        inline_data = getattr(part, "inline_data", None)
                                        if inline_data and inline_data.data:
                                            self._playback_buffer.append(inline_data.data)

                        tool_call = getattr(response, "tool_call", None)
                        if tool_call and tool_call.function_calls:
                            await _handle_tool_call(list(tool_call.function_calls))

                    if not received_any:
                        raise ConnectionError("Sessão de voz encerrada pelo servidor.")

            async def _send_screen() -> None:
                """Hybrid model: the voice model watches a low-res, change-gated view of the screen."""
                last_frame: Optional[ScreenFrame] = None
                last_sent = 0.0
                while not self._stop_event.is_set():
                    await asyncio.sleep(SCREEN_STREAM_INTERVAL_SECONDS)
                    # While a visual task runs, its agent already looks at the screen: save tokens.
                    if self._active_runs:
                        continue
                    try:
                        frame = await asyncio.to_thread(
                            capture_primary_screen, SCREEN_STREAM_QUALITY, SCREEN_STREAM_MAX_WIDTH
                        )
                    except Exception as exc:
                        logger.debug("Captura para tela ao vivo falhou: %s", exc)
                        continue
                    changed = last_frame is None or compute_frame_diff(last_frame, frame) >= SCREEN_STREAM_MIN_CHANGE_PCT
                    stale = time.monotonic() - last_sent >= SCREEN_STREAM_KEEPALIVE_SECONDS
                    if not (changed or stale):
                        continue
                    async with send_lock:
                        await session.send_realtime_input(
                            video=types.Blob(data=frame.image_bytes, mime_type="image/jpeg")
                        )
                    last_frame = frame
                    last_sent = time.monotonic()

            async def _net_watcher() -> None:
                """A dropped Wi-Fi/cable can leave the socket open and silent for ~40s: notice it
                in seconds instead, so Jarvis says 'sem internet' and comes back by itself."""
                misses = 0
                while not self._stop_event.is_set():
                    await asyncio.sleep(NET_WATCH_INTERVAL_SECONDS)
                    if await internet_ok():
                        self._probe_works = True
                        misses = 0
                        continue
                    misses += 1
                    if misses >= 2 and self._probe_works:
                        raise ConnectionError("Sem internet.")

            async def _go_away_watcher() -> None:
                while not self._stop_event.is_set():
                    await asyncio.sleep(0.2)
                    if go_away_deadline and (
                        not active_batches or time.monotonic() >= go_away_deadline[0]
                    ):
                        raise ConnectionError("Renovando sessão (go_away do servidor).")

            tasks = [
                asyncio.create_task(_send_mic()),
                asyncio.create_task(_receive_server()),
                asyncio.create_task(_go_away_watcher()),
                asyncio.create_task(_net_watcher()),
            ]
            if self.stream_screen:
                tasks.append(asyncio.create_task(_send_screen()))
            try:
                done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for task in pending:
                    task.cancel()
                for task in done:
                    exc = task.exception()
                    if exc is not None:
                        raise exc
            finally:
                for task in tasks:
                    task.cancel()
                for task in list(batch_tasks):
                    task.cancel()
                # Never leave a visual loop driving the desktop across a reconnect.
                self._cancel_active_runs()

    async def _wait_for_internet(self, mic_queue: asyncio.Queue[bytes]) -> bool:
        """If the internet is down, wait (showing it) until it is back. Returns True when it had
        been down, False when the internet is fine (the problem is elsewhere)."""
        if await internet_ok():
            self._probe_works = True
            return False
        self._connected = False
        console.print("[yellow]Sem internet. Volto sozinho quando a conexão voltar...[/yellow]")
        self.status.set("reconectando", "Sem internet — volto sozinho")
        self._clear_playback()
        started = time.monotonic()
        while not self._stop_event.is_set():
            while not mic_queue.empty():  # what was said offline can't be heard: drop it
                try:
                    mic_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
            await asyncio.sleep(NET_WAIT_POLL_SECONDS)
            if await internet_ok():
                self._probe_works = True
                console.print(
                    f"[green]Internet de volta (fora por {time.monotonic() - started:.0f}s). Reconectando...[/green]"
                )
                self.status.set("reconectando")
                return True
        return True

    async def run(self) -> None:
        """Start voice streaming loop with automatic session resumption."""
        mic_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=32)
        loop = asyncio.get_running_loop()

        def _enqueue_mic(pcm: bytes) -> None:
            try:
                mic_queue.put_nowait(pcm)
            except asyncio.QueueFull:
                pass

        def _mic_callback(indata: np.ndarray, frames: int, time_info, status) -> None:
            if self._stop_event.is_set():
                return
            loop.call_soon_threadsafe(_enqueue_mic, indata.tobytes())
            try:  # the floating orb "breathes" with the voice (throttled, never blocks)
                rms = float(np.sqrt(np.mean(np.square(indata.astype(np.float32))))) / 32768.0
                self.status.level(min(1.0, rms * 8.0))
            except Exception:
                pass

        def _speaker_callback(outdata: np.ndarray, frames: int, time_info, status) -> None:
            bytes_needed = frames * 2
            pcm = self._playback_buffer.read_exact(bytes_needed)
            outdata[:] = np.frombuffer(pcm, dtype=np.int16).reshape(-1, 1)

        prewarm_caches()  # scan shortcuts/Store apps in background so the 1st "abre X" is instant
        self.status.start()
        self.status.set("conectando")
        self._install_console_close_handler()
        # Ctrl+Shift+Q works during the whole voice session (not only inside a visual task).
        hotkey_monitor = EmergencyStopMonitor(
            on_abort=lambda: loop.call_soon_threadsafe(self._emergency_stop, hotkey_monitor)
        )
        try:
            hotkey_monitor.start()
        except Exception as exc:
            console.print(f"[yellow]Atalho global indisponível: {escape(str(exc))}[/yellow]")
        in_dev = sd.query_devices(kind="input")["name"]
        out_info = sd.query_devices(kind="output")["name"] if self.speak_replies else "Desativada (modo ação direto)"

        console.print(
            Panel.fit(
                f"[bold green]Modo Voz para Ações Ativo[/bold green]\n"
                f"Modelo de Voz: [cyan]{self.voice_model}[/cyan] | Tela: [cyan]{DEFAULT_MODEL}[/cyan]\n"
                f"Microfone: [cyan]{in_dev}[/cyan] | Fala do agente: [cyan]{out_info}[/cyan]\n"
                f"Tela ao vivo para a voz: [cyan]{'ligada (baixa resolução, só quando muda)' if self.stream_screen else 'desligada'}[/cyan]\n"
                "Fale sua ordem (pode encadear vários passos ou corrigir falando 'cancela').\n"
                "Ações irreversíveis pedem confirmação: diga 'confirma' ou 'não'.\n"
                "Segurança: mova o mouse para um canto da tela ou pressione [bold]Ctrl+Shift+Q[/bold] para abortar ações.\n"
                "Pressione [bold]Ctrl+C[/bold] no terminal para sair.",
                title="Jarvis",
                border_style="green",
            )
        )

        input_stream = sd.InputStream(
            samplerate=INPUT_SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=INPUT_CHUNK_FRAMES,
            callback=_mic_callback,
        )
        output_stream = (
            sd.OutputStream(
                samplerate=OUTPUT_SAMPLE_RATE,
                channels=1,
                dtype="int16",
                blocksize=OUTPUT_CHUNK_FRAMES,
                latency="high",
                callback=_speaker_callback,
            )
            if self.speak_replies
            else None
        )

        with input_stream:
            if output_stream is not None:
                output_stream.start()
            backoff = 0.6
            try:
                while not self._stop_event.is_set():
                    self._connected = False
                    try:
                        await self._run_session(mic_queue)
                        backoff = 0.6
                    except asyncio.CancelledError:
                        break
                    except Exception as exc:
                        if self._stop_event.is_set():
                            break
                        if await self._wait_for_internet(mic_queue):
                            # The internet was down: not the model's fault. Keep the model and the
                            # conversation (resumption handle) and reconnect right away.
                            backoff = 0.6
                            continue
                        if self._connected:
                            backoff = 0.6  # the session worked: a routine renewal, reconnect fast
                        else:
                            self._connect_failures += 1
                            if self._connect_failures >= 3 and self.voice_model != FALLBACK_VOICE_MODEL:
                                console.print(
                                    f"[yellow]Modelo de voz {escape(self.voice_model)} indisponível; "
                                    f"usando o reserva {FALLBACK_VOICE_MODEL}.[/yellow]"
                                )
                                self.voice_model = FALLBACK_VOICE_MODEL
                                self._session_handle = None  # a handle belongs to the old model
                                self._connect_failures = 0
                            if self._connect_failures >= 3 and self._session_handle:
                                # The resumption handle may be stale/rejected: start a fresh session.
                                self._session_handle = None
                                console.print("[yellow]Iniciando sessão nova (retomada falhou).[/yellow]")
                        console.print(f"[yellow]Reconectando sessão mantendo contexto ({escape(str(exc))})...[/yellow]")
                        self.status.set("reconectando")
                        self._clear_playback()
                        while not mic_queue.empty():
                            try:
                                mic_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                break
                        await asyncio.sleep(backoff)
                        backoff = min(backoff * 2.0, 5.0)
            finally:
                hotkey_monitor.stop()
                self._cancel_active_runs()
                self.status.close()
                if output_stream is not None:
                    output_stream.stop()
                    output_stream.close()
