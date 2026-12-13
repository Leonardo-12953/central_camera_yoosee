# Changelog

Todas as mudanças relevantes do LYSec Play. O projeto usa versionamento
semântico (`APP_VERSION` em `app.py`).

## Não lançado

### Interface e cache

- Estáticos do Live Viewer e do painel do Central agora usam `?v=<versão>`,
  evitando que o navegador fique com `player.js`/`style.css` antigos após uma
  atualização.
- HTML do viewer continua com `Cache-Control: no-store`; estáticos versionados
  podem ficar em cache por mais tempo.
- Corrigidos estilos inline bloqueados pelo CSP do viewer (avisos de LGPD).
- Adicionado favicon ao Central e ao Live Viewer, usando a marca do projeto
  (`static/favicon.ico`, com 16, 32, 48 e 256 px).
- O executável `CentralCameras` agora usa a mesma marca como ícone nativo
  (`icon=` em `central_cameras.spec`).
- Reiniciar o Central logo em seguida não joga mais o painel para a porta 5001:
  a checagem de porta passou a usar `SO_REUSEADDR` para ignorar conexões em
  `TIME_WAIT`.

### Câmeras e IA

- Novo liga/desliga de IA **por câmera** no cartão do Ao vivo: desligar encerra
  o worker daquela câmera, limpa caixas/rostos e para de salvar novos eventos,
  snapshots e recortes; as demais câmeras continuam iguais e o vídeo não é
  reiniciado. Religar cria um worker novo. A escolha é persistida em
  `detection_enabled` (`inherit`/`true`/`false`) e pode ser feita também pela
  engrenagem da câmera.
- A transição agora espera o worker antigo terminar e verifica o desligamento
  antes de salvar cada snapshot/rosto, evitando fotos residuais depois do
  clique.

### Painel

- A página inicial agora mostra um resumo do Ao vivo: câmeras conectadas,
  estado da IA e quantidade de rostos recentes (atualiza a cada 10s).

### Desempenho da IA

- O OpenCV passou a ser limitado a 4 threads (antes usava todos os núcleos em
  cada inferência). Medição com o YOLOv9-t: ~429 ms de CPU por inferência com
  8 threads contra ~234 ms com 4, com latência igual ou melhor. Ajustável por
  `LYSEC_CV_THREADS`.
- Novo portão de movimento: com a cena parada e sem pessoas rastreadas, a
  inferência é pulada; qualquer mudança de pixels religa a análise na hora e
  uma análise completa roda a cada 3s como segurança. Nas cenas vazias do
  teste, a CPU do viewer caiu de ~121% para ~32% com o portão ligado. Pode ser
  desligado em *Ajustes da IA* (`motion_gate`).
- Leitura dos frames do FFmpeg sem cópias duplicadas de memória.

### Notificações e eventos

- Novo alerta assíncrono quando a IA registra uma pessoa: webhook (JSON), ntfy
  e Telegram (com o snapshot anotado). Os canais são opcionais e combináveis;
  o envio usa uma fila própria e nunca bloqueia a detecção. Configurável em
  *Notificações*, no Ao vivo, ou pela seção `notifications` do
  `live_viewer/config.json`.
- Botão **Enviar teste** no diálogo de notificações: valida webhook, ntfy e
  Telegram na hora, com resultado separado por canal, sem esperar uma detecção
  real e sem precisar salvar antes.
- Nova página **Eventos** no Central (`/eventos`), com filtro por câmera,
  miniaturas dos snapshots, atualização automática a cada 20s e estado vazio
  amigável. Usa o proxy `/ao-vivo` e exige login.
- As configurações de IA/notificações do viewer só podem ser lidas pelo
  administrador através do Central, pois podem conter tokens e URLs secretas.
- Testes novos para validação dos canais, montagem do webhook, entrega em
  thread, enfileiramento do snapshot e bloqueio de convidados.

### Privacidade

- Desligar “Mostrar recortes de rosto” agora limpa imediatamente a fila e o
  estado da API, além de esconder a faixa lateral no player. Antes, as fotos
  antigas continuavam aparecendo.

### Qualidade

- Adicionado workflow de testes em push/PR (`unittest` + lint crítico com
  `ruff`).
- Novos testes para cache-busting, sanitização de prefixo e limpeza dos
  recortes de rosto.
- README atualizado com instruções de teste e solução de problemas de cache.

## 1.5.2

- Versão estável atual; sem alteração de número nesta rodada.
