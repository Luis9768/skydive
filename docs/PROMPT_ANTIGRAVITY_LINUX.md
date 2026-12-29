Você vai adaptar o projeto **Jarvis** (pasta deste repositório) para rodar no meu notebook com **Zorin OS (Linux)**. Hoje ele só funciona no Windows 10. Sou usuário não técnico: explique em português simples o que está fazendo e só me pergunte o que for realmente decisão minha.

## O que é o Jarvis
Agente local em Python de voz + visão com Google Gemini que controla o computador:
- `src/voice.py`: conversa por voz com o Gemini Live (modelo `gemini-live-1`) e chama ferramentas (abrir app/site, atalhos, volume, perfis do Chrome, pesquisa em sites, ler/preencher/desfazer documentos Word).
- `src/main.py` + `src/agent.py` + `src/executor.py`: loop de visão (captura a tela com `mss`, o Gemini decide o clique, `pyautogui` executa).
- `src/status_overlay.py` + `src/orb.py`: ícone animado flutuante (orbe com ondas da voz).
- `src/dashboard.py`: painel local de tokens e custo (127.0.0.1:8765).
- Leia o `README.md` e os testes em `tests/` antes de mexer.

## Regras obrigatórias
1. **Segurança**: a chave fica em `.env` (`GEMINI_API_KEY=...`). Nunca mostre, imprima, copie nem faça commit desse arquivo. Crie o `.env` a partir do `.env.example` e me peça para colar a chave nele.
2. Mantenha sempre: `pyautogui.FAILSAFE = True` (mouse no canto para parar), o atalho de emergência **Ctrl+Shift+Q** e o cancelamento por voz.
3. **Não quebre o Windows**: o mesmo código precisa continuar rodando lá. Deixe o código do Windows como está e coloque o do Linux atrás de `sys.platform.startswith("linux")`, de preferência em módulos novos (ex.: `src/linux/...`). Os testes atuais têm que continuar passando no Windows; marque os que só valem no Windows com `pytest.mark.skipif`.
4. **Git**: trabalhe numa branch `linux-zorin`. Pode fazer commits locais, mas **não faça push sem me perguntar**. Nunca suba `.env`, `*.db`, tokens, senhas, nomes reais de pessoas ou empresas (use nomes genéricos nos exemplos).
5. Não teste a voz com o microfone de verdade antes de garantir que as ações estão simuladas ou pedindo confirmação: barulho do ambiente pode virar comando.

## Passo 1: diagnóstico (me mostre antes de seguir)
- Versão do Zorin (`cat /etc/os-release`) e tipo de sessão (`echo $XDG_SESSION_TYPE`). `pyautogui`, `mss` e `pynput` precisam de **X11 (Xorg)**. Se estiver em Wayland, me explique como escolher "Zorin OS on Xorg" na tela de login.
- Instale o que faltar: `python3-venv`, `python3-dev`, `libportaudio2`/`portaudio19-dev` (para `sounddevice`), `xdotool`, `wmctrl`, `python3-tk` ou GTK (para o ícone), `xclip` (para `pyperclip`), `pulseaudio-utils` ou `wireplumber` (para o volume).
- Crie `.venv`, rode `pip install -r requirements.txt` e depois `pytest -q`. Liste o que falha e por quê.

## Passo 2: adaptar módulo por módulo (equivalente no Linux)
- `src/window.py` (usa `pygetwindow` e `ctypes.windll`): listar janelas, título e processo da janela ativa, ativar/minimizar/maximizar com `xdotool`/`wmctrl` ou `python-xlib`/`ewmh` (processo via `_NET_WM_PID` + `/proc`). Ajuste de DPI vira "não faz nada".
- `src/system_control.py` (volume via COM): `pactl` (ou `wpctl`) para ler e ajustar volume e mudo.
- `src/app_launcher.py` (atalhos do Menu Iniciar, apps UWP, pastas do Windows, Explorador via PowerShell): ler os arquivos `.desktop` (`/usr/share/applications`, `~/.local/share/applications`, flatpak `/var/lib/flatpak/exports/share/applications`), abrir com `gtk-launch`/`gio launch`; pastas ("Documentos", "Downloads", "Imagens"…) via `xdg-user-dir`; abrir arquivos/sites com `xdg-open`. O gerenciador de arquivos é o Nautilus ("Arquivos"): tente reaproveitar a janela aberta (D-Bus `org.freedesktop.FileManager1`) em vez de abrir uma nova a cada pedido.
- `src/chrome_profiles.py`: o `Local State` fica em `~/.config/google-chrome/Local State` (ou `~/.config/chromium`); o executável é `google-chrome`/`google-chrome-stable`. Descubra como saber de qual perfil é cada janela no Linux (título, `WM_CLASS`…). Se não der, abra sempre com `--profile-directory="Profile N"`.
- `src/ui_tree.py` (leitura de botões via UI Automation do Windows): no Linux use AT-SPI (`gi.repository.Atspi`) se for simples; senão deixe desligado no Linux (equivalente a `--no-ui-tree`).
- `src/status_overlay.py` (janela em camadas do Win32): refaça a janela do ícone com Tk ou GTK, transparente, sempre por cima, sem roubar foco e "clique atravessa" quando estiver executando. Reaproveite `render_orb` de `src/orb.py` (PIL/numpy, já funciona no Linux). No Windows o ícone é escondido das capturas (`WDA_EXCLUDEFROMCAPTURE`); no Linux não existe isso, então esconda o ícone durante a captura ou apague a área dele na imagem antes de mandar ao Gemini, para ele nunca "ver" o próprio ícone.
- `src/documents.py` (preenche documentos pelo Word via COM, com desfazer): no Linux use o caminho que já existe com `python-docx` (`fill_document`) e abra com `xdg-open` (LibreOffice). Para "desfazer", guarde uma cópia antes de cada preenchimento e restaure a última. Lembre que o LibreOffice trava o arquivo aberto (arquivo `.~lock`): feche/recarregue o documento antes de regravar.
- `src/main.py`: a trava de "uma instância só" (`CreateMutexW`) vira trava de arquivo (`fcntl.flock`, em `$XDG_RUNTIME_DIR`).
- `src/voice.py`: o tratamento de "fechar o terminal" (`SetConsoleCtrlHandler`) vira `signal` (SIGHUP/SIGTERM/SIGINT), cancelando as tarefas e fechando o ícone. As instruções do modelo citam atalhos e apps do Windows (Win+M, Explorador de Arquivos…): no Linux, troque pelo equivalente do Zorin (ex.: Super+D para mostrar a área de trabalho, "Arquivos" no lugar do Explorador).
- `src/executor.py`: confira os nomes de teclas do `pyautogui` no X11 (a tecla Windows vira Super) e que Ctrl+Shift+Q funciona com `pynput`.

## Passo 3: inicialização
- Crie `iniciar_jarvis.sh` (ativa o `.venv` e roda `python -m src.main --voice`) e `abrir_painel_jarvis.sh`.
- Crie atalhos `.desktop` com os ícones `assets/jarvis.png` e `assets/jarvis_painel.png`, no menu de aplicativos e na área de trabalho.

## Passo 4: testes
- `pytest -q` tem que passar no Linux.
- Teste de verdade, nesta ordem, me mostrando o resultado de cada um: abrir a calculadora, mudar o volume, abrir a pasta Documentos, abrir um site, trocar de guia no Chrome, abrir um perfil do Chrome, preencher um `.docx` de teste e desfazer, o ícone aparece e anima, fechar o terminal fecha tudo.
- No fim, me dê um resumo do que funciona, do que ficou de fora e de como iniciar o Jarvis. Pergunte antes de fazer push.
