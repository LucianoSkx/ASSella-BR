# Idiomas (i18n)

O idioma é detectado nesta ordem: configuração `language` (QSettings) →
variável `ASSELLA_LANG` → locale do sistema (`QLocale`/`LANG`). Sem
catálogo para o idioma, a UI fica em inglês (o texto-fonte é a chave).

## Adicionar um idioma

1. Rode `python3 scripts/extract_i18n.py <code>` (ex.: `es`, `de_DE`) —
   cria `src/res/i18n/<code>.json` com todas as chaves `tr("...")` do
   código, valor = chave (inglês) onde faltar tradução.
2. Traduza os valores no JSON. Mantenha intactos: placeholders `{0}`,
   `{1}`…, tags HTML, quebras de linha e nomes de produtos (Steam,
   SLSsteam, ASSella…).
3. `python3 scripts/extract_i18n.py --check <code>` deve passar sem
   pendências; `python3 scripts/test_i18n.py` valida placeholders/tags.

## Traduzir novas strings no código

Envolva textos visíveis com `tr(...)`, ex.: `QPushButton(tr("Save"))`,
`label.setText(tr("Hello {0}").format(name))`. Textos já traduzidos não
precisam de nada novo no catálogo além do passo 1. Strings construídas
fora de chamadas de UI (diálogos via variáveis, listas) também podem ser
embrulhadas diretamente: `tr("Download")`.

> Título/atalho: a troca de idioma vale a partir da próxima inicialização
> (widgets já construídos não são re-traduzidos em runtime).