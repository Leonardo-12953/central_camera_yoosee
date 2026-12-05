# Central de Câmeras — guia rápido

Este pacote já vem pronto. **Não é necessário instalar Python, Git ou qualquer
outro programa.**

O programa é distribuído como **pasta**: mantenha `CentralCameras.exe` (ou
`CentralCameras` no Linux) junto da pasta `_internal`.

## 1. Abrir o programa

### Windows

1. Extraia o `.zip` em uma pasta comum, como `Documentos` ou `Desktop`.
2. Dê dois cliques em `CentralCameras.exe`.
3. O navegador abre sozinho.
4. Mantenha a janela preta aberta enquanto estiver usando. Para encerrar, feche
   essa janela ou pressione `Ctrl+C`.

> Se aparecer “O Windows protegeu o computador”, clique em **Mais informações**
> → **Executar assim mesmo**.

#### Iniciar junto com o Windows (opcional)

Na pasta `scripts\windows`:

- `verificar_requisitos.bat` — confere executável, FFmpeg, config e porta.
- `instalar_autostart.bat` — coloca o LYSec Play na inicialização do usuário
  atual (sem precisar de administrador).
- `remover_autostart.bat` — desfaz a inicialização automática.

### Linux

```bash
chmod +x CentralCameras
./CentralCameras
```

O navegador abre automaticamente. Mantenha o terminal aberto enquanto usa.

## 2. Criar o acesso do administrador (primeiro uso)

Na primeira vez, o navegador mostra a tela **Criar acesso do administrador**:

1. Escolha um usuário (pode deixar `admin`).
2. Crie uma senha com pelo menos 8 caracteres.
3. Confirme a senha.
4. Clique em **Criar acesso e continuar**.

Essa senha será pedida sempre que alguém abrir o programa. Guarde-a.

### Adicionar contas de convidados

Somente o administrador pode criar contas e trocar senhas:

1. Entre com a conta de administrador.
2. Clique em **Usuários** no menu.
3. Informe usuário e senha do convidado e clique em **Adicionar conta**.

As contas de **convidado** podem ver as gravações, usar a busca, assistir ao
vivo e baixar vídeos. Elas **não podem** alterar configurações, renomear
câmeras, trocar senhas nem gerenciar outras contas. Para trocar a senha de um
convidado, use **Usuários → Definir nova senha**; para remover o acesso, use
**Remover**.

## 3. Configurar a pasta das gravações

1. Clique em **Configurações**.
2. Informe o caminho completo da pasta onde as câmeras salvam os vídeos.
   - Clique em **Procurar pasta** para navegar pelas unidades e pastas do
     computador e selecionar a pasta de gravações.
   - Ou cole o caminho manualmente.
   - Windows: abra a pasta no Explorador, clique na barra de endereço e copie.
     Exemplo: `D:\Gravacoes`.
   - Linux: exemplo `/mnt/hd/gravacoes`.
3. Escolha por quantos dias as gravações serão guardadas (mínimo 2 dias).
4. Clique em **Salvar configurações**. O programa confere se a pasta existe
   antes de salvar.

## 4. Ver as gravações

Na tela inicial, clique em **Ver gravações** na câmera desejada. Você pode:

- assistir à prévia no navegador;
- clicar em **Abrir** para abrir o vídeo em outra aba;
- clicar em **Baixar** para salvar o arquivo;
- buscar por data ou por parte do nome do arquivo.

Se a prévia não aparecer, use **Abrir** ou **Baixar**. Alguns navegadores não
reproduzem vídeos em H.265/HEVC; o arquivo baixado abre no VLC ou no player do
Windows.

## 5. Câmeras ao vivo (RTSP → HLS)

A aba **Ao vivo** usa o FFmpeg. O programa procura, nesta ordem:

1. o caminho em `LYSEC_FFMPEG` (no `.env`);
2. `bin\ffmpeg.exe` ao lado do programa;
3. o `ffmpeg` instalado no `PATH`.

Se o vídeo ao vivo não abrir, rode `scripts\windows\verificar_requisitos.bat`
e confira o log em `live_viewer_data\logs\central_sidecar.log`.

As câmeras podem ser adicionadas pela engrenagem/cartão do **Ao vivo**, sem
editar arquivos. A senha nunca é exibida de volta: deixe o campo em branco para
manter a senha salva.

## Acessar pelo celular ou outro computador

Na tela inicial aparece o endereço de acesso pela rede, por exemplo:

```text
http://192.168.0.10:5000/
```

O celular ou outro computador precisa estar na **mesma rede**. O login será
pedido normalmente.

Se não abrir, libere a porta `5000` no firewall do Windows (rede privada) ou do
roteador.

> **Segurança:** use uma senha longa e exclusiva, mantenha o programa apenas na
> **rede privada/local** e **não exponha a porta na internet**. Prefira uma rede
> Wi-Fi confiável; convidados só devem receber contas quando realmente
> precisarem de acesso.

## Alterar ou recuperar a senha

- Para trocar a senha do administrador: entre no programa e clique em
  **Alterar senha**.
- Para redefinir a senha de um convidado: entre como administrador, abra
  **Usuários** e clique em **Definir nova senha** na conta desejada.
- Para recuperar a senha do administrador: na tela de login, no **próprio
  computador**, clique em **Esqueci a senha** e crie uma nova.

A recuperação não funciona por outro aparelho da rede, por segurança.

## Arquivos importantes

| Arquivo | Conteúdo |
|---|---|
| `config.json` | Pasta das gravações, dias de retenção e nomes das câmeras. |
| `auth.json` | Usuário e senha (senha protegida por hash). |
| `.secret_key` | Chave interna de sessão. |
| `central_cameras.log` | Registro de funcionamento e erros. |
| `live_viewer_data/` | Config, senhas, streams, logs e eventos do Ao vivo. |

Se a pasta do programa não permitir gravação, o programa usa automaticamente
`%APPDATA%\CentralCameras` no Windows.

**Backup:** copie `config.json`, `auth.json` e `live_viewer_data/config.json`
para um lugar seguro. As senhas das câmeras ficam em
`live_viewer_data/secrets.json` — proteja esse arquivo.

Os eventos do Ao vivo (snapshots e recortes) são apagados automaticamente após
7 dias por padrão. Para mudar, ajuste `event_retention_days` em
`live_viewer_data/config.json` (`0` desativa a limpeza).

## Problemas comuns

- **O navegador não abriu:** abra manualmente `http://127.0.0.1:5000`.
- **A porta 5000 está ocupada:** o programa usa a próxima porta livre e mostra o
  endereço correto na janela.
- **Antivírus bloqueou:** adicione a pasta do programa às exceções.
- **O Windows bloqueou o arquivo:** botão direito → **Propriedades** →
  **Desbloquear** → **Aplicar**.
- **Erro ao abrir:** a pasta `_internal` foi separada do executável. Extraia o
  `.zip` novamente e mantenha a pasta inteira.
- **Quero atualizar:** substitua o executável **e** a pasta `_internal` juntos.
  Mantenha `config.json` e `auth.json`.
