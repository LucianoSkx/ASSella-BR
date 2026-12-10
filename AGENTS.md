# ASSella-BR — regras do fork

Fork de [niwia/ASSella](https://github.com/niwia/ASSella) (gerenciador de downloads
de depots do Steam, Qt/Python, Linux) traduzido para português brasileiro (pt-BR).

## Regra central: escopo do fork

**Não mexemos no código do programa.** Nada de lógica de negócio, comportamento,
fluxos, algoritmos ou APIs internas (`src/core/`, `src/managers/`, tarefas,
download, parsing, etc. ficam como no upstream).

Este fork mexe **somente** em:

1. **Tradução** — catálogo `src/res/i18n/pt_BR.json` e o embrulho `tr()` das
   strings voltadas ao usuário;
2. **Interface visual** — textos exibidos (labels, títulos, menus, diálogos,
   CLI/TUI, Web UI, logs) e ajustes mínimos de layout para o texto traduzido
   caber (ex.: largura da nav de Configurações);
3. **Distribuição do fork** — README, `install.sh` e canal de update apontando
   para as releases **deste** repo, botão do GitHub, badges, About;
4. **Release** — tag `v*` compilada pelo GitHub Actions
   (`.github/workflows/build-appimage.yml`).

Qualquer mudança fora disso precisa ser explicitamente pedida pelo mantenedor.

## Tradução (i18n)

- Infra: `src/utils/i18n.py`. Catálogo JSON chaveado pelo **texto-fonte em
  inglês**; fallback = o próprio texto. Idioma detectado de: setting `language`
  → `ASSELLA_LANG` → locale do sistema (`QLocale`/`LANG`).
- Adicionar idioma = novo arquivo `src/res/i18n/<code>.json` (mesmas chaves,
  valores traduzidos). Detalhes em `src/res/i18n/README.md`.
- **Placeholders intactos**: `{0}`, `{1:.1f}`, `%s`, `%d` etc. ficam iguais na
  tradução; **tags Rich** (`[bold]`, `[green]`) também.
- **Não traduzir dados**: nomes de jogos/usuários, valores de configuração,
  chaves de settings, paths, IDs, comandos (exceto a prosa ao redor deles).
- Strings legitimamente idênticas em PT/EN (ex.: `Online`, `E-mail`,
  templates só com placeholders) entram em `IDENTICAL_OK` em
  `scripts/extract_i18n.py` — não force tradução.
- Antes de commitar tradução:
  `scripts/extract_i18n.py --check pt_BR` (0 pendentes) e
  `scripts/test_i18n.py` PASS.
- Strings novas vindas do upstream (sync) devem ser embrulhadas em `tr()` e
  traduzidas seguindo as mesmas regras. NÃO traduzir comentários-fonte de
  arquivos Lua/dados sincronizados do upstream.
- A tradução pt-BR foi produzida com auxílio de IA, pela Muse Ember 1.1. Manter essa
  divulgação no README e nas notas de release.

## Upstream

- Remotes: `origin` = este fork (único push); `upstream` = `niwia/ASSella`
  (só fetch, nunca push).
- Fonte de sync: **somente a branch `main`** do upstream (linha estável).
  Não mergear `beta`/`canary` direto: são linhas de dev, dezenas de commits
  à frente e divergentes; só entram quando o upstream promovê-las à `main`
  ou a uma tag estável.
- Procedimento (manual, a cada release/tag estável nova no upstream):
  1. `git fetch upstream`
  2. `git merge upstream/main` — merge, nunca rebase nem force-push na
     `main` publicada.
  3. Conflito: vale a lógica nova do upstream. Reaplicar por cima apenas
     embrulho `tr()`, catálogo e ajuste visual mínimo. Depois conferir os
     pontos que o merge pode reverter para `niwia/...`: botão do GitHub
     (`bottom_titlebar.py`), updater (`version.py`, `app_update_manager.py`,
     `self_update.py`), README/badges e `install.sh`.
  4. `scripts/extract_i18n.py --check pt_BR`: traduzir só o delta (string EN
     nova/alterada = chave nova no catálogo; nunca editar a chave).
  5. Testes da seção de commits + suítes das áreas tocadas pelo merge.
  6. Versão vem do merge (`src/res/version`); release conforme a seção
     Releases.
- Assets compartilhados (`docs/`, `voices.json`, `broadcast.json`): chegam
  pelo merge da `main`. Em runtime as URLs de dados (`voices.json`,
  `broadcast.json`, `setup_byparr.sh`) continuam apontando para a branch
  `beta` do upstream, como já está (este fork só tem `main`).
- O canal de update do app (checagem de versão, download e `.zsync`) aponta
  para **este** fork (`LucianoSkx/ASSella-BR`).
- Sem sync automático (cron/PR): conflito de tradução exige resolução manual
  de qualquer forma; automação só geraria PR quebrado. Reavaliar se o
  upstream passar a lançar com cadência alta.

## Releases

- Versão em `src/res/version`. Release = tag `vX.Y.Z` (estável, sem sufixo
  beta/dev/rc) em commit já pushado.
- O push da tag pode não disparar o workflow no fork; dispare manualmente:
  `gh workflow run "Build and Release AppImage" --ref vX.Y.Z -f channel=stable -f draft=true -f publish=true -f run_preflight=true`
- O workflow cria a release em **draft** com changelog de
  `docs/changelogs/<versão>.md`; publicar com
  `gh release edit vX.Y.Z --draft=false`.
- Notas da release em `docs/changelogs/<versão>.md` (pt-BR, curta).

## Commits e testes

- Conventional Commits, assunto em uma linha (inglês, como no histórico).
- Identidade local deste repo: já configurada; não altere.
- Não commitar/pushar sem o mantenedor pedir.
- Antes de declarar pronto: suítes afetadas em `scripts/test_*.py`,
  `scripts/smoke_import_check.py`, `compileall` e o `--check` da tradução.
  Rodar com `QT_QPA_PLATFORM=offscreen ASSELLA_NO_REEXEC=1 .venv/bin/python`.
- Responder ao mantenedor em português brasileiro (pt-BR).