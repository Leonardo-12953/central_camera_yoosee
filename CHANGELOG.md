# Changelog — LYSec Play / Central Câmeras

Histórico de versões do projeto. A fonte da versão é `APP_VERSION` em `app.py`.

## [1.5.2] — 2026-12-09
- Inclui o yt-dlp obrigatoriamente no pacote Windows/Linux (correção do commit 313f41f): fontes públicas do YouTube voltam a funcionar no executável.
- Tag `v1.5.2` (commit fb4df2c), lançada a partir da `main` após o merge do PR #1.

## [1.5.1] — 2026-12-06
- Checklist da v1.5.0 + ajustes de rostos/IA (commit 3dc5406).
- Tag `v1.5.1` criada a partir do commit 3dc5406 quando ele ainda estava somente na branch `feature/v1.5.0`; o merge para a `main` só aconteceu em 2026-12-09 (PR #1).
- Atenção: esta release NÃO inclui a correção do yt-dlp — o pacote Windows dela falha em fontes públicas do YouTube. Use a 1.5.2.

## [1.5.0] — nunca lançada
- O código 1.5.0 existiu apenas na branch `feature/v1.5.0` (commits 80991e9–2485f59, 2026-12-05) e nunca recebeu tag nem release. O conteúdo foi lançado como 1.5.1. A numeração pública pula de 1.4.0 para 1.5.1 por esse motivo.

## [1.4.0] — 2026-11-25
- Tag `v1.4.0` (commit 126882e).
- Ressalva: até esta versão não existia `APP_VERSION` no código — as versões 1.0 a 1.4 existiam apenas nas mensagens de commit, nas tags e nas releases.

## Procedimento de release
1. Terminar o trabalho na branch e abrir o PR.
2. Revisar e mesclar o PR na `main`.
3. Subir a versão (`APP_VERSION` em `app.py`) num commit separado, só da versão, dentro do PR da release.
4. Só então criar a tag `vX.Y.Z` a partir da `main` — o workflow publica a release automaticamente.
5. Atualizar este CHANGELOG a cada release.
6. Nunca taguear um commit que ainda está só na branch, nem mover tags já publicadas.
