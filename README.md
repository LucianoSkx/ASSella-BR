<p align="center">
  <img src="docs/public/logo.png" width="128" height="128" alt="ASSella Logo" />
</p>

<h1 align="center">ASSella-BR</h1>

<p align="center">
  <strong>Fork do ASSella traduzido para português brasileiro (pt-BR)</strong>
</p>

<p align="center">
  Gerenciador de download de depots do Steam com extras, companheiro do SLSsteam,
  feito em Qt para Linux e ARM64 — agora com interface, CLI, Web UI e logs em português.
</p>

<p align="center">
  <a href="https://github.com/LucianoSkx/ASSella-BR/releases"><img src="https://img.shields.io/github/v/tag/LucianoSkx/ASSella-BR?label=beta&color=orange" alt="Beta Release"></a>
  <a href="https://github.com/LucianoSkx/ASSella-BR/releases/latest"><img src="https://img.shields.io/github/v/release/LucianoSkx/ASSella-BR?label=stable&color=brightgreen" alt="Stable Release"></a>
  <a href="https://github.com/LucianoSkx/ASSella-BR/releases"><img src="https://img.shields.io/badge/arch-x86__64%20%7C%20arm64-blue" alt="x86_64 | ARM64"></a>
  <a href="https://github.com/LucianoSkx/ASSella-BR/stargazers"><img src="https://img.shields.io/github/stars/LucianoSkx/ASSella-BR?color=f4c8ab" alt="GitHub Stars"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue.svg" alt="License"></a>
</p>

<p align="center">
  <a href="https://github.com/LucianoSkx/ASSella-BR/releases">Releases</a> &middot;
  <a href="https://assella.pages.dev/install">Guia de instalação (upstream)</a> &middot;
  <a href="https://github.com/niwia/ASSella">ASSella original</a>
</p>

---

### Instalação rápida

Baixe o AppImage mais recente na [página de releases](https://github.com/LucianoSkx/ASSella-BR/releases/latest) ou instale pelo terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/LucianoSkx/ASSella-BR/main/install.sh | bash
```

O instalador baixa o AppImage deste fork (com a tradução pt-BR). Para o passo a passo completo (Steam Deck etc.), veja a [documentação oficial](https://assella.pages.dev/install).

### Capturas de tela (pt-BR)

<p align="center">
  <img src="screenshots/principal-ptbr.png" width="900" alt="Tela principal do ASSella-BR em português, sem painel de atividade recente" />
</p>

<p align="center">
  <img src="screenshots/configuracoes-ptbr.png" width="900" alt="Configurações do ASSella em português, com seletor de idioma" />
</p>

<p align="center">
  <img src="screenshots/biblioteca-ptbr.png" width="900" alt="Biblioteca de jogos em português" />
</p>

### Idiomas

A interface é localizável por catálogos JSON em [`src/res/i18n/`](src/res/i18n/): o inglês é o texto-fonte e cada idioma é um arquivo (ex.: `pt_BR.json`), com fallback automático para o inglês. O idioma é detectado das configurações, da variável `ASSELLA_LANG` ou do locale do sistema, e pode ser trocado em **Configurações → ASSella → Idioma** (vale após reiniciar).

O português brasileiro está completo: interface gráfica, CLI/TUI, Web UI, logs e o template do SLSsteam. Para adicionar um idioma, veja [`src/res/i18n/README.md`](src/res/i18n/README.md).

### Sobre este fork

ASSella-BR é um fork de [niwia/ASSella](https://github.com/niwia/ASSella) mantido por [LucianoSkx](https://github.com/LucianoSkx), com tradução pt-BR completa e pequenos ajustes (ex.: botão do GitHub apontando para este repositório). Bugs de tradução: abra uma issue aqui; bugs do ASSella em si: considere reportar também no repo original.

A tradução para português foi produzida com auxílio de inteligência artificial, pela Muse Ember 1.1, com verificação automatizada de placeholders/cobertura e revisão visual das telas. Encontrou um erro de tradução? Abra uma issue.

Licença: GPL-3.0 (ver [`LICENSE`](LICENSE)).