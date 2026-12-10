# Contribuindo com o ASSella-BR

Obrigado pelo interesse! Este é um fork de tradução do ASSella (upstream:
[niwia/ASSella](https://github.com/niwia/ASSella)). As regras completas do fork
estão em [`AGENTS.md`](AGENTS.md) — leia antes de abrir um PR.

---

## Escopo das contribuições

Este fork mexe **somente** em:

- **Tradução** — catálogo `src/res/i18n/<code>.json` e embrulho `tr()` de strings visíveis;
- **Interface visual** — textos exibidos e ajustes mínimos de layout;
- **Distribuição** — README, instalador e canal de update deste repo;
- **Documentação** deste fork.

**Não mexemos na lógica do programa** (comportamento, fluxos, downloads, parsing):
melhorias de código pertencem ao [upstream](https://github.com/niwia/ASSella).
Mudanças fora do escopo acima só com pedido explícito do mantenedor.

## Branch e workflow

- Este fork tem uma única branch: **`main`**. PRs devem ter como base a `main`.
- Sincronizações com o upstream são merges manuais da branch `main` dele
  (ver `AGENTS.md`).

## Setup local

```bash
git clone https://github.com/LucianoSkx/ASSella-BR.git
cd ASSella-BR
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python src/main.py
```

## Tradução (i18n)

- Catálogos JSON em `src/res/i18n/` chaveados pelo texto-fonte em inglês;
  fallback automático para o inglês. Detalhes em `src/res/i18n/README.md`.
- Placeholders (`{0}`, `%s`…) e tags Rich ficam intactos; não traduza dados
  (nomes, paths, IDs, valores de configuração).
- Antes de commitar: `scripts/extract_i18n.py --check pt_BR` (0 pendentes) e
  `scripts/test_i18n.py` PASS.
- Rode as suítes afetadas (`scripts/test_*.py`) com
  `QT_QPA_PLATFORM=offscreen ASSELLA_NO_REEXEC=1 .venv/bin/python`.

## Commits

- Conventional Commits, assunto em uma linha.
- A tradução pt-BR foi produzida com auxílio de IA, pela Muse Ember 1.1;
  contribuições traduzidas com IA devem manter essa divulgação no README/notas.

Obrigado por ajudar a manter o ASSella acessível em português!