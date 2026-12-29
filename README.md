# Jarvis — Gemini Computer Use

Agente local autônomo de controle de computador em Python usando a API oficial do Google Gemini (`google-genai`) e o modelo rápido `gemini-3.5-flash-lite` (com `ThinkingLevel.MINIMAL`).

O agente captura a tela principal **e lê a estrutura da janela ativa (Windows UI Automation)**, envia imagem + lista de elementos + objetivo + histórico para o Gemini, recebe uma ação em JSON (Pydantic) e executa com segurança. Quando o alvo está na lista de elementos, o clique vai no centro exato do botão (`element_id`); quando não está (tela remota do AnyDesk, vídeo, imagem), usa coordenadas `0..1000` da imagem, com zoom de refinamento para alvos pequenos.

### Percepção híbrida
- **Estrutura da janela (UI Automation, via ctypes, sem dependências)**: ~100 ms por leitura, até 80 elementos visíveis (botões, campos, links, abas, itens de lista). Desligue com `--no-ui-tree`.
- **Tela ao vivo no modo voz**: o modelo de voz recebe a tela em baixa resolução (768 px, só quando ela muda, no máximo a cada 2 s, pausada durante tarefas visuais) para entender "isso aqui", "essa janela". Custa tokens extras; desligue com `--no-screen-stream`.
- **Memória do PC** (`.skydive_memory.db`): fatos aprendidos sobre o computador e apelidos de apps (ex.: `calculadora → calc.exe`) reutilizados nas próximas tarefas.

## Estrutura do Projeto

- `src/models.py`: Schemas Pydantic (`AgentAction`, `StepRecord`, `TaskRunResult`) para `click`, `double_click`, `right_click`, `type`, `hotkey`, `scroll`, `wait`, `focus_window`, `minimize_window`, `maximize_window`, `open_app`, `set_volume`, `set_mute` e `done`.
- `src/ui_tree.py`: Leitura da estrutura da janela ativa via Windows UI Automation (COM puro em ctypes).
- `src/system_control.py`: Volume exato do Windows (COM `IAudioEndpointVolume`), sem mexer em sliders.
- `src/app_launcher.py`: Abertura de apps/sites por atalhos, Store apps e memória de apelidos.
- `src/memory.py`: Memória SQLite (episódios, fatos do PC, apelidos de apps).
- `src/screen.py`: Captura leve do monitor principal com `mss`, compressão JPEG com `Pillow` e diff visual pós-ação.
- `src/window.py`: Controle determinístico de janelas (`focus_window`, `minimize_window`, `maximize_window`) e DPI Awareness no Windows.
- `src/executor.py`: Execução segura com `pyautogui`, suporte a acentos/ABNT2 via clipboard (`pyperclip`), failsafe e atalho global de emergência.
- `src/agent.py`: Integração com `google-genai`, scratchpad persistente para tarefas longas e detecção anti-estagnação.
- `src/voice.py`: Modo de voz em tempo real focado em ações (`--voice`, silencioso por padrão; use `--speak` se quiser respostas faladas), com fila sequencial FIFO, compressão de contexto e retomada de sessão.
- `src/chrome_profiles.py`: Abre um perfil do Google Chrome direto pelo nome falado ("entra no perfil da Ana", "Chrome da empresa com a letra A"), sem a tela de escolha. Lê os perfis do próprio Chrome na hora (nada fica salvo no código) e traz a janela para frente se o perfil já estiver aberto.
- `src/telemetry.py`: Registro local (SQLite `.skydive_metrics.db`) de cada chamada ao Gemini (tokens por tipo, tempo, erro, custo estimado), de cada comando de voz e de cada tarefa. Preços editáveis em `pricing.json`.
- `src/dashboard.py` + `src/dashboard.html`: Painel local em http://127.0.0.1:8765 (só no seu PC) com tokens, custo estimado, tempo de resposta, erros, modelos e tarefas; atualiza a cada 10 s. Abra com `Abrir_Painel_Jarvis.bat` ou o atalho "Jarvis Painel".
- `src/status_overlay.py` + `src/orb.py`: Orbe flutuante animado do Jarvis: anéis de HUD girando e ondas de voz que crescem quando você fala. A cor mostra o estado (ciano ouvindo, azul executando, âmbar confirme, vermelho parado) e um rótulo aparece embaixo. Arraste para onde quiser (a posição fica salva). Roda num processo separado, fecha junto quando você fecha o terminal, nunca pega o foco, deixa o clique passar enquanto o agente age e fica fora das capturas de tela. Respeita "Mostrar animações" do Windows.
- `assets/`: Ícones dos atalhos (`jarvis.ico`, `jarvis_painel.ico`) e o gerador `make_icons.py`, que usa o mesmo desenho do orbe.
- `src/main.py`: CLI interativa com `rich` (limite padrão de `30` passos por tarefa).
- `tests/test_core.py`: Testes unitários para schemas, conversão de coordenadas, execução simulada e formatação de histórico.

## Segurança Obrigatória

- **`pyautogui.FAILSAFE = True`**: Mover o mouse para **qualquer um dos quatro cantos** da tela aborta a execução na hora. (Se o cursor já estiver parado num canto quando a tarefa começa, ele é afastado 40 px para não abortar o primeiro clique; durante a tarefa, o canto continua abortando.)
- **Atalho global de emergência**: `Ctrl+Shift+Q` interrompe a tarefa atual e cancela tudo que estava na fila — no modo voz funciona durante a sessão inteira. Também dá para dizer "para"/"cancela".
- **Confirmação por voz**: ações irreversíveis (enviar, apagar, comprar) esperam "confirma" ou "não" (30 s). Se a tela mudar enquanto você decide, a ação não é executada.
- **Atalhos de envio** (`Ctrl+Enter` etc.) são bloqueados no modo rápido de voz; só rodam numa tarefa com confirmação.
- **Limite de passos**: Padrão de `15` passos por tarefa (configurável via `--max-steps`).
- **Ações irreversíveis**: Ações marcadas como potencialmente destrutivas/irreversíveis são logadas com destaque (`[ALERTA - AÇÃO IRREVERSÍVEL]`) antes da execução.

## Instalação

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Edite o arquivo `.env` e adicione sua chave:

```env
GEMINI_API_KEY=sua_chave_aqui
```

### Linux (Ubuntu / Debian)

> **Aviso importante sobre X11 vs Wayland:**
> O `pyautogui`, `mss` e `pynput` funcionam de forma confiável em sessões **X11**. No **Wayland**, o controle global de mouse/teclado e a captura de tela costumam ser bloqueados ou restritos pelo compositor por motivos de segurança.
> Se você estiver no Wayland, recomenda-se alternar para **Ubuntu on Xorg / X11** na tela de login antes de rodar o agente.

Instale as dependências de sistema necessárias para `pyautogui`, `pyperclip` e `tkinter`:

```bash
sudo apt update
sudo apt install -y python3-venv python3-tk python3-dev xclip xsel scrot
```

Crie e ative o ambiente virtual:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Edite o `.env` com sua `GEMINI_API_KEY`.

## Como Usar

Com o ambiente virtual ativado:

```bash
# Modo interativo (pergunta o objetivo e o modo de execução)
python -m src.main

# Passando o objetivo direto com confirmação manual antes de cada ação
python -m src.main "Abrir o Bloco de Notas e escrever Olá mundo" --confirm

# Modo automático com limite customizado de passos
python -m src.main "Abrir a calculadora" --auto --max-steps 10

# Modo de interação por voz em tempo real (Gemini Live API)
python -m src.main --voice
# ou dê dois cliques em Iniciar_Jarvis.bat / no atalho "Jarvis" da área de trabalho

# Voz sem enviar a tela ao vivo (economiza tokens)
python -m src.main --voice --no-screen-stream

# Voz sem o indicador flutuante na tela
python -m src.main --voice --no-status-indicator

# Painel de consumo e comportamento (abre o navegador)
python -m src.dashboard
```

O custo do painel é uma **estimativa** pela tabela paga do Google (https://ai.google.dev/gemini-api/docs/pricing); no plano gratuito o custo real é zero. No modo voz silencioso o modelo Live ainda gera (e cobra) tokens de saída.

## Testes

```bash
pytest -v
```
