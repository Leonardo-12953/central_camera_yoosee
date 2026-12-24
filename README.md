# 📹 LYSec Play

Central de câmeras Yoosee no navegador: organiza as gravações que o Yoosee
Desktop salva no computador e transforma aqueles nomes incompreensíveis em
câmeras, datas e horários legíveis.

## Por que existe

Eu tinha 4 câmeras Yoosee e nenhum cartão de memória. A solução foi instalar o
Yoosee Desktop no Windows e gravar direto no HD da máquina — o armazenamento
estava resolvido, mas achar as gravações virou um problema.

O Yoosee salvava tudo em pastas e arquivos com IDs numéricos enormes, e esses
nomes não podiam ser alterados sem risco de quebrar o funcionamento do programa.
Na prática, encontrar o vídeo de um horário específico era garimpar no escuro.

Foi daí que surgiu o LYSec Play: ele lê a estrutura original do Yoosee sem
mexer em nada e traduz os IDs para nomes de câmera e para data/hora de verdade.
O Yoosee continua funcionando normalmente; quem ganha uma interface simples é
você.

## O que ele faz

- Dá nomes fáceis às câmeras (“Portão”, “Garagem”…) sem renomear as pastas
  originais.
- Converte os nomes dos arquivos em data e hora legíveis.
- Permite assistir, abrir e baixar as gravações pelo navegador.
- Busca gravações por data ou por parte do nome do arquivo.
- Apaga automaticamente as gravações mais antigas que o prazo configurado.
- Exige login e pode ser acessado pelo celular ou por outro computador da mesma
  rede.
- Separa **administrador** e **convidados**: o administrador configura o sistema,
  cria contas e troca senhas; os convidados apenas veem e baixam gravações.
- Na aba **Ao vivo**, identifica pessoas, desenha as caixas sobre o vídeo, salva
  eventos com snapshot e mostra recortes de rostos/placas nas laterais.

> O programa **não grava** as câmeras. Ele organiza e exibe as gravações que o
> Yoosee Desktop já salva no computador.

![Tela inicial](assets/img_homepage.png)

![Gravações de uma câmera](assets/img_feed.png)

## Como rodar

Baixe o pacote mais recente na página de
[Releases](https://github.com/Leonardo-12953/central_camera_yoosee/releases).
Não é preciso instalar Python nem usar o terminal.

**Windows:** extraia o `.zip` e dê dois cliques em `CentralCameras.exe`.

**Linux:**

```bash
chmod +x CentralCameras
./CentralCameras
```

O navegador abre sozinho. No primeiro acesso, crie o usuário e a senha do
administrador, informe a pasta onde o Yoosee salva as gravações e, se quiser,
cadastre os convidados em **Usuários**. Pronto.

Passo a passo completo, com senha, arquivos e problemas comuns:
[COMO_USAR.md](COMO_USAR.md).

## Acessar pelo celular ou outro computador

O programa já fica disponível na rede local. Use o endereço mostrado na tela
inicial — algo como `http://192.168.0.10:5000/` — em um aparelho conectado à
mesma rede. Se não abrir, libere a porta `5000` no firewall.

## Visualização ao vivo (LYSec Play | Live Viewer)

O painel inclui a aba **Ao vivo**, servida pelo Live Viewer (RTSP → HLS), que
agora faz parte desta mesma pasta em `live_viewer/`. Basta iniciar o Central:
ele sobe o viewer automaticamente em `http://127.0.0.1:8088` e o encerra junto
com o Central.

- O código do viewer (`app.py`, templates, estáticos) fica em `live_viewer/`.
  Os **dados de execução** (config, senhas, streams, logs, eventos) ficam em uma
  pasta separada e gravável: `live_viewer_data/` ao lado do executável ou o
  caminho definido em `LYSEC_VIEWER_DATA`. Assim o pacote pode ficar somente
  leitura sem quebrar o viewer.
- Pela interface do viewer dá para **adicionar câmeras**, **alterar o nome**,
  **editar todas as configurações de acesso** pela engrenagem no cartão e
  **remover câmeras**, sem editar arquivos. Por segurança, a **senha não é
  devolvida ao navegador**: o campo aparece vazio e, se ficar em branco ao
  salvar, a senha atual é mantida. A remoção encerra o stream e a IA, apaga a
  senha salva, os eventos e os snapshots dela; as demais câmeras continuam
  funcionando.
- Cada cartão tem um botão **IA ligada/desligada** para parar a detecção
  **somente naquela câmera**, sem reiniciar o vídeo. Ao desligar, o worker de
  visão é encerrado, as caixas e a fila de rostos são limpas e novos eventos,
  snapshots e recortes deixam de ser salvos; o histórico existente permanece.
  A escolha fica em `detection_enabled` da câmera (`inherit`, `true` ou
  `false`) e também pode ser alterada pela engrenagem ou pelo
  `live_viewer/config.json`.
- Para adicionar uma câmera pública, use **Adicionar câmera → Câmera pública**:
  só precisa do nome e do link `https://www.youtube.com/watch?v=...` de uma
  transmissão ao vivo (ou de uma URL `.m3u8`). O viewer preenche o resto
  automaticamente; o `yt-dlp` é usado apenas nesse caso.
- O viewer pode começar sem nenhuma câmera: a tela mostra um aviso e o botão
  **Adicionar câmera**. Câmeras cuja senha ainda não foi cadastrada são
  ignoradas com uma mensagem no log, sem impedir o viewer de abrir.
- Se o viewer já estiver em execução, o Central apenas se conecta a ele e não
  interfere no processo existente.
- Para usar um viewer em outra máquina, desmarque o início automático e ajuste
  a URL do serviço nas configurações.
- O log do processo iniciado pelo Central fica em
  `live_viewer_data/logs/central_sidecar.log` (ou em `live_viewer/logs/` quando
  rodando a partir do código).

### Visão computacional no Ao vivo

O viewer identifica **pessoas** usando YOLOv9-t em ONNX (`cv2.dnn`) e OC-SORT
para manter o `track_id` entre frames. Veículos continuam sendo detectados só
internamente, para tentar capturar a placa. Ele **não abre uma segunda conexão
RTSP**: um FFmpeg auxiliar lê a própria playlist HLS do viewer, e as caixas são
desenhadas em um `<canvas>` sobre o player, sem recodificar o vídeo.

- Só pessoas aparecem no overlay, sem nome de classe nem percentual. A faixa
  **esquerda** mostra rostos (YuNet) e a **direita** mostra placas (heurística
  local, sem OCR), em fila: ao encher, o mais antigo sai. É captura local de
  imagem — não há reconhecimento facial, OCR nem banco de identidades.
- A configuração fica em `detection` dentro de `live_viewer/config.json`:
  `enabled`, `model`, `model_url`, `input_size`, `confidence` (padrão `0.25`),
  `iou`, `fps` (amostragem, padrão `2`), `max_width`, `classes` (deixe `person`),
  `max_age`, `min_track_len`, `event_cooldown_seconds`, `event_retention_days`
  (padrão `7`; use `0` para nunca apagar), `snapshot`, `prefer_cuda`,
  `face_model`, `face_model_url`, `face_confidence` (padrão `0.5`), `crop_queue_size`,
  `crop_attempts`, `crop_refresh_seconds`, `crop_faces` e `motion_gate`.
- Para economizar CPU, o OpenCV é limitado a 4 threads e a inferência é pulada
  quando a cena está parada e sem pessoas. Qualquer movimento religa na hora;
  uma análise completa roda a cada 3s como garantia. O interruptor
  **“Economizar CPU em cenas paradas”** fica em *Ajustes da IA*. Em máquinas
  mais modestas, `LYSEC_CV_THREADS=2` reduz ainda mais o consumo.
- Para desativar em uma câmera específica, adicione `"detection_enabled": false`
  ao objeto dela em `cameras`. Para desativar em todas, use
  `"detection": { "enabled": false }`.
- Os modelos são baixados uma vez: YOLOv9 do
  [Kalray/yolov9](https://huggingface.co/Kalray/yolov9/resolve/main/yolov9t.onnx)
  e YuNet do
  [OpenCV Zoo](https://github.com/opencv/opencv_zoo/raw/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx),
  ambos em `live_viewer/models/`. Eventos deduplicados por `track_id`, snapshots
  anotados e recortes `face_*.jpg`/`plate_*.jpg` ficam em
  `live_viewer/events/<id-da-camera>/`.
- A estimativa de velocidade dos veículos ainda não está pronta; os recortes de
  placa ficam salvos para servir de base a essa etapa futura.
- A interface consulta `GET /api/detections` (estado por câmera) e
  `GET /api/events` (histórico recente, com URL do snapshot).

- As dependências `numpy` e `opencv-python-headless` já estão em
  `requirements.txt`. Se elas faltarem ou o modelo não puder ser obtido, o
  player continua funcionando normalmente — apenas a IA fica indisponível.
- O modelo YOLO ONNX é distribuído pelo autor sob **AGPL-3.0**; ele não é incluído
  no zip e é baixado em tempo de execução. YuNet é **Apache-2.0** e o rastreador
  OC-SORT adaptado é **MIT** (créditos em `live_viewer/vision/tracker/__init__.py`).

### Notificações de detecção

Quando a IA registra uma pessoa, o viewer pode avisar por **webhook**,
**ntfy** e/ou **Telegram**. Configure no botão **Notificações** da aba Ao vivo
ou pela seção `notifications` do `live_viewer/config.json`:

- `webhook_url`: recebe um `POST` JSON com câmera, horário, pessoas, caixa e
  `snapshot_url`.
- `ntfy_topic` e `ntfy_server` (padrão `https://ntfy.sh`): publica o alerta no
  tópico; o corpo inclui câmera, horário e link quando `public_url` é definido.
- `telegram_bot_token` e `telegram_chat_id`: envia o snapshot como foto na
  conversa (ou texto, se o arquivo não existir).
- `public_url`: endereço acessível do sistema para gerar links clicáveis nos
  alertas, por exemplo `http://192.168.0.10:5000/ao-vivo`.
- `enabled`: liga/desliga todos os canais de uma vez.

O envio é assíncrono, com fila pequena e descarte com aviso no log se um
serviço externo ficar lento — a análise das câmeras não espera a rede. Use o
botão **Enviar teste** no diálogo para validar os canais na hora; o resultado
aparece separado por canal e não exige salvar antes. A página **Eventos** do
Central (`/eventos`) lista os últimos snapshots com filtro por câmera e
atualização automática; ela usa o proxy `/ao-vivo` e exige login. As
configurações de IA e notificações só são expostas ao administrador, pois podem
conter tokens.

**Para distribuir:** envie a pasta `central_cameras/` inteira, mas **remova
`live_viewer/secrets.json` e `live_viewer/config.json` antes** — as senhas e os
tokens de notificação ficam lá em texto puro (permissão `600`) e não devem
acompanhar o pacote. O exemplo
`live_viewer/config.example.json` pode ser distribuído. No computador de
destino, crie `secrets.json` com as chaves usadas em `config.json`. Segmentos
HLS, logs, `models/` e `events/` são gerados em execução e não precisam ser
enviados.

No executável empacotado, o próprio `CentralCameras.exe` roda o viewer com
`--live-viewer`: **não é preciso ter Python instalado** no computador de
destino. Se `numpy`/`opencv-python-headless` não estiverem disponíveis no
executável, o vídeo ao vivo continua funcionando e apenas a IA fica
indisponível, com aviso no log.

O ícone do executável e o favicon do painel usam a marca em
`static/favicon.ico`, em formato ICO com 16, 32, 48 e 256 px. O arquivo é
incluído automaticamente no pacote.

### FFmpeg

O viewer precisa do **FFmpeg** com `libx264` e AAC. O programa procura, nesta
ordem: `LYSEC_FFMPEG`, uma cópia em `bin/ffmpeg.exe` (ou `vendor/ffmpeg/`),
`ffmpeg` no `PATH`. Para distribuir sem instalar nada, coloque `ffmpeg.exe` em
`bin/` antes de rodar `build_windows.bat`; o executável copia o binário para o
pacote. Sem FFmpeg, o log explica exatamente o que falta.

## Rodar a partir do código

```bash
python3 -m venv venv
source venv/bin/activate        # Windows: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

Acesse `http://127.0.0.1:5000`. O servidor usa **Waitress** por padrão; para
desenvolvimento com recarga automática, use `FLASK_DEBUG=1`.

Para gerar os executáveis:

```bat
build_windows.bat
```

```bash
./build_linux.sh
```

Os pacotes saem em `dist/`. Opções avançadas de rede, sessão e limpeza estão
documentadas no [.env.example](.env.example).

## Testes e desenvolvimento

```bash
python -m unittest discover -s tests -v
```

O GitHub Actions roda esses testes e um lint crítico (`ruff`) em push/PR.

### A interface não atualiza depois de uma alteração

Os arquivos do Live Viewer usam um `?v=<hash>` automático e o painel do Central
usa a versão do app. Se a tela ainda continuar antiga (por exemplo, em uma aba
aberta há muito tempo), force a recarga com `Ctrl+F5`. O HTML é servido com
`no-store`; o cache antigo só afetava JS/CSS.
