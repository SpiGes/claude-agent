# check=error=true
# Image of the agent. Supply chain (see README, "Dependencies"): the base images are pinned by tag and digest, the
# Python and npm tools by version and hash (tools/), the binaries downloaded with curl by SHA-256, and the apt
# packages come from signed repositories, in their latest version at the build. A warning of the Docker build
# checks fails the build (check=error=true).

# Versions of the tools installed by version, with the SHA-256 published for each download, updated by hand
# (README, "Dependencies"). They're redeclared (ARG without value) in the stage, just before the instruction that
# uses them. The base images stay written in full in their FROM lines, which Dependabot updates.
ARG GIT_PPA_FINGERPRINT=E1DD270288B4E6030699E45FA1715D88E1DF1F24
ARG GH_VERSION=2.106.0
ARG GH_SHA256=d76d387b8fe7619b9b7bfdf40883fa2b38f6e80cf773a3f4b1fcd5e8070ab346
ARG REPORTGENERATOR_VERSION=5.6.2
ARG ILSPYCMD_VERSION=11.2.0.10050
ARG DOTNET_EF_VERSION=10.0.16
ARG DOTNET_EF_SHA256=c0b787bf1af90d874b251c800449049f408d891bb353fe6aa1aff9c36a596a8e
ARG HELM_VERSION=v3.22.1
ARG HELM_SHA256=896cf63684a42a723d61c980369d6e588330927deb13676ca0d85006dd6da0ea
ARG DART_SASS_VERSION=1.102.0
ARG DART_SASS_SHA256=2a2ce6036f94534b39356252b1a3d4aa7879ab139c73bf62f7c9b5beafcfc367

# Node.js runtime, copied later instead of installed via apt to control the exact version.
FROM node:24.23.0-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS node-source

# Betterleaks: secret scanner, copied later from its official image (a static Go binary), so that Dependabot updates
# it like the other base images (README, "Secret scanner").
FROM ghcr.io/betterleaks/betterleaks:v1.10.1@sha256:f345c1ac502abc51ec334c3d815ad18a79fb1509555fc4496b2cb88e760681b3 AS betterleaks-source

# hadolint: linter of the Dockerfiles, copied later from its official image (a static Haskell binary), so that Dependabot
# updates it like the other base images; used by the pre-push hook and by the CI workflow (README, "Development").
FROM hadolint/hadolint:v2.16.1@sha256:e34c5043282e5d76212d5aff8e0cf002fb9348d6ccf19bd487b4a4675a16ff6d AS hadolint-source

# Base image: .NET SDK, needed to build/test the backend (ASP.NET Core, PostgreSQL, Oracle).
# The Ubuntu release (noble = 24.04) is pinned in the tag, so that it only changes on purpose
# (the git PPA below also targets noble); the digest pins the exact build, updated by Dependabot.
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble@sha256:aff8e56307cc2389d1b07d60a2d9512402361d445be6e24630e1edf89ae50bcd

# The image doesn't set a USER: launch.sh runs the container with the account of the person (--user $(id -u):$(id -g)).
# checkov:skip=CKV_DOCKER_3: the container runs with the account of the person (launch.sh, --user)
# checkov:skip=CKV_DOCKER_2: interactive container, no orchestrator acts on a health status

# A failing command in a pipe fails the RUN instruction (e.g. a failed download piped into gpg).
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        # HTTP client, used for downloads and connectivity checks.
        curl \
        # GPG, used to verify signed packages/keys.
        gnupg \
        # Command-line JSON processor.
        jq \
        # Line ending conversion (`dos2unix`/`unix2dos`), used to keep the CRLF files of the backend
        # unchanged after an edit.
        dos2unix \
        # File type, encoding and line ending detection (e.g. BOM, CRLF checks).
        file \
        # Hex dump (`xxd`), used to inspect the first bytes of a file (e.g. BOM).
        xxd \
        # Binary inspection tools (e.g. `strings`, to look for a name in a compiled assembly).
        binutils \
        # Python runtime, used by the Python tools below and by the scripts of the agent.
        python3 \
        # Virtual environments (`python3 -m venv`): the Python tools of the image, and the environments of
        # the agent (e.g. for the Git hooks of a repository).
        python3-venv \
        # Excel (.xlsx) reading/writing from Python, used to inspect workbooks (e.g. ITAR_K
        # templates: defined names, hidden worksheets, cell values) without a .NET project.
        python3-openpyxl \
        # YAML reading from Python, used to process a rendered Helm manifest or a values file in a script.
        python3-yaml \
        # Fast text search (`rg`), preferred default for plain-text search.
        ripgrep \
        # Fast file search (`fd`), installed as `fdfind` on Ubuntu, aliased below.
        fd-find \
        # Compact recursive directory listing.
        tree \
        # XML query/validation from the shell.
        xmlstarlet \
        # PostgreSQL client (`psql`).
        postgresql-client \
        # OpenSSH client (`ssh`, `scp`, `sftp`), e.g. to run programs on a non-production SAS server. A password
        # is given through SSH_ASKPASS with SSH_ASKPASS_REQUIRE=force, never on a command line.
        openssh-client \
        # Required by Puppeteer (used by mermaid-cli) to extract the downloaded Chromium archive.
        unzip \
        # Audio recorder used by the voice dictation of Claude Code (`/voice`), with its PulseAudio
        # backend: the microphone is reached through the WSLg audio server, when launch.sh mounts it
        # (AGENT_VOICE_INPUT=1).
        sox \
        libsox-fmt-pulse \
        # Font files: without any installed font, chrome-headless-shell renders shapes but no
        # diagram text (Liberation is metric-compatible with Arial/Times, used across the
        # Puppeteer/Chrome-in-Docker ecosystem for this exact purpose).
        fonts-liberation \
        # --- Runtime shared libraries required by chrome-headless-shell (Puppeteer/mermaid-cli), ---
        # --- used to render Mermaid diagrams to PNG. Chrome itself is not installed as a package; ---
        # --- Puppeteer downloads its own chrome-headless-shell binary at npm install time. ---
        # GLib/GObject/GIO: base object system and low-level I/O used by Chromium.
        libglib2.0-0t64 \
        # NSPR: Netscape Portable Runtime, used by NSS.
        libnspr4 \
        # NSS: cryptography/TLS library used by Chromium (also provides libnssutil3).
        libnss3 \
        # ATK: accessibility toolkit interface exposed by Chromium's rendering engine.
        libatk1.0-0t64 \
        # ATK-Bridge: bridges ATK to the platform's accessibility bus.
        libatk-bridge2.0-0t64 \
        # D-Bus: inter-process communication used internally by Chromium.
        libdbus-1-3 \
        # X11 windowing system libraries linked by Chromium even in headless mode.
        libx11-6 \
        libxcomposite1 \
        libxdamage1 \
        libxext6 \
        libxfixes3 \
        libxrandr2 \
        # GBM: generic buffer management, used for GPU buffer allocation.
        libgbm1 \
        # XCB: low-level X11 client library.
        libxcb1 \
        # xkbcommon: keyboard handling library.
        libxkbcommon0 \
        # ALSA: audio library linked by Chromium.
        libasound2t64 \
        # AT-SPI: assistive technology service provider interface, used by the accessibility bridge.
        libatspi2.0-0t64 \
    && rm -rf /var/lib/apt/lists/* \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd

# Corporate proxy / internal CA certificates, trusted so HTTPS calls (apt, npm, dotnet, pip, ...)
# work behind the corporate proxy. Mode 0644 whatever the mode of the clone: the user of the container
# mustn't be able to add a certificate to them.
COPY --chmod=0644 certs/bit-proxy-ca.pem /usr/local/share/ca-certificates/bit-proxy-ca.crt
COPY --chmod=0644 certs/nexus-ca.pem /usr/local/share/ca-certificates/nexus-ca.crt
COPY --chmod=0644 certs/swissgov-root.cer /usr/local/share/ca-certificates/swissgov-root.crt
RUN update-ca-certificates

# Git, from the "Ubuntu Git Maintainers" PPA instead of the Ubuntu archive: Ubuntu 24.04 provides
# git 2.43, while 2.48 or higher is needed to create worktrees with relative paths
# (worktree.useRelativePaths, set below). With absolute paths, the worktrees can't be opened from
# the host (e.g. in VSCode), since the container paths don't exist there. The PPA signing key is
# checked against its fingerprint; the build fails if the installed git is older than 2.48.
ARG GIT_PPA_FINGERPRINT
RUN install -d -m 0755 /etc/apt/keyrings \
    && curl -fsSL "https://keyserver.ubuntu.com/pks/lookup?op=get&options=mr&search=0x${GIT_PPA_FINGERPRINT}" \
        | gpg --dearmor -o /etc/apt/keyrings/git-core-ppa.gpg \
    && gpg --show-keys --with-colons /etc/apt/keyrings/git-core-ppa.gpg \
        | grep -q "^fpr:::::::::${GIT_PPA_FINGERPRINT}:" \
    && chmod go+r /etc/apt/keyrings/git-core-ppa.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/git-core-ppa.gpg] https://ppa.launchpadcontent.net/git-core/ppa/ubuntu noble main" \
        > /etc/apt/sources.list.d/git-core-ppa.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg --compare-versions "$(dpkg-query -W -f='${Version}' git)" ge "1:2.48"

# GitHub CLI (`gh`), used by the agent for GitHub API actions (issues, pull requests), authenticated
# through GH_TOKEN (.env). The .deb package of the GitHub release, checked against its published SHA-256
# and updated by hand (README, "Dependencies"): the apt repository of GitHub keeps the latest version only,
# so a version can't be pinned there. Installed after Git, which it depends on. Deliberately not wired
# into git (no `gh auth setup-git`): git operations keep their own dedicated PAT (GIT_CONFIG_*).
ARG GH_VERSION GH_SHA256
RUN curl -fsSL -o /tmp/gh.deb "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.deb" \
    && echo "${GH_SHA256}  /tmp/gh.deb" | sha256sum -c - \
    && apt-get install -y --no-install-recommends /tmp/gh.deb \
    && rm /tmp/gh.deb

# Code coverage report generator (`reportgenerator`), turns the coverlet output of the backend
# tests into a readable report per file.
ARG REPORTGENERATOR_VERSION
RUN dotnet tool install dotnet-reportgenerator-globaltool --version "${REPORTGENERATOR_VERSION}" --tool-path /opt/dotnet-tools \
    && ln -s /opt/dotnet-tools/reportgenerator /usr/local/bin/reportgenerator

# .NET decompiler (`ilspycmd`), used to read the code of a NuGet package (e.g.
# `ilspycmd -t <Namespace.Type> ~/.nuget/packages/<package>/<version>/lib/<tfm>/<assembly>.dll`) when the
# behaviour of a library must be checked rather than assumed. Since 11.2, the package ships a native binary per
# runtime, extracted with the mode of the archive (owner execute only): the store is made readable and executable
# for every user, since the agent doesn't run as root.
ARG ILSPYCMD_VERSION
RUN dotnet tool install ilspycmd --version "${ILSPYCMD_VERSION}" --tool-path /opt/dotnet-tools \
    && chmod -R a+rX /opt/dotnet-tools/.store/ilspycmd \
    && ln -s /opt/dotnet-tools/ilspycmd /usr/local/bin/ilspycmd

# EF Core command-line tools (`dotnet ef`), used to create and check the migrations of the SpiGes repositories
# (the `CreateMigration*.ps1` scripts call it). The major follows the SDK: a tool of a newer major needs its own
# runtime. Unlike the two tools above, the package is pinned by SHA-256 too: the .nupkg of nuget.org is checked
# against its hash, then its signatures (Microsoft author signature, nuget.org repository signature; revocation
# checked offline, as at run time below), and the tool is installed from that local file only (`<clear />`), so
# no other package is fetched.
ARG DOTNET_EF_VERSION DOTNET_EF_SHA256
RUN mkdir /tmp/dotnet-ef \
    && curl -fsSL -o "/tmp/dotnet-ef/dotnet-ef.${DOTNET_EF_VERSION}.nupkg" \
        "https://api.nuget.org/v3-flatcontainer/dotnet-ef/${DOTNET_EF_VERSION}/dotnet-ef.${DOTNET_EF_VERSION}.nupkg" \
    && echo "${DOTNET_EF_SHA256}  /tmp/dotnet-ef/dotnet-ef.${DOTNET_EF_VERSION}.nupkg" | sha256sum -c - \
    && NUGET_CERT_REVOCATION_MODE=offline dotnet nuget verify --all "/tmp/dotnet-ef/dotnet-ef.${DOTNET_EF_VERSION}.nupkg" \
    && printf '<configuration><packageSources><clear /><add key="local" value="/tmp/dotnet-ef" /></packageSources></configuration>' \
        > /tmp/dotnet-ef/nuget.config \
    && dotnet tool install dotnet-ef --version "${DOTNET_EF_VERSION}" --tool-path /opt/dotnet-tools \
        --configfile /tmp/dotnet-ef/nuget.config \
    && ln -s /opt/dotnet-tools/dotnet-ef /usr/local/bin/dotnet-ef \
    && rm -r /tmp/dotnet-ef

# Helm (`helm template`), renders the charts of the gitops repository per environment
# (values-<env>.yaml), to check a change before it's pushed. Only the client binary is used: no
# cluster access is configured. The archive is checked against its published SHA-256.
ARG HELM_VERSION HELM_SHA256
RUN curl -fsSL -o /tmp/helm.tgz "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" \
    && echo "${HELM_SHA256}  /tmp/helm.tgz" | sha256sum -c - \
    && tar -xzf /tmp/helm.tgz -C /tmp linux-amd64/helm \
    && install -m 0755 /tmp/linux-amd64/helm /usr/local/bin/helm \
    && rm -rf /tmp/helm.tgz /tmp/linux-amd64

# Dart Sass, the `sass` binary that Hugo calls to compile the SCSS of a Docsy site (e.g. the
# handbooks), to check a site build before it's pushed. Hugo itself isn't installed: each site
# brings its own version through the npm package `hugo-extended`. The version follows the
# `dart_sass` entry of `tool-versions.json` in the SpiGes handbook. The archive is checked
# against its published SHA-256.
ARG DART_SASS_VERSION DART_SASS_SHA256
RUN curl -fsSL -o /tmp/dart-sass.tgz "https://github.com/sass/dart-sass/releases/download/${DART_SASS_VERSION}/dart-sass-${DART_SASS_VERSION}-linux-x64.tar.gz" \
    && echo "${DART_SASS_SHA256}  /tmp/dart-sass.tgz" | sha256sum -c - \
    && tar -xzf /tmp/dart-sass.tgz -C /opt \
    && ln -s /opt/dart-sass/sass /usr/local/bin/sass \
    && rm /tmp/dart-sass.tgz

# Python tools, one virtual environment each, from a lock with the versions and hashes of every package, transitive
# ones included (tools/python/<tool>/requirements.txt): wheels only, nothing outside the lock, pip removed afterwards.
# yq: YAML processor (also xq, tomlq), used to read/patch single fields (e.g. Helm values-*.yaml) without a full
# rewrite. semgrep: pattern-based static analysis (C#, TypeScript, YAML), used by the code-review/security-review skills;
# its launcher runs pysemgrep from the PATH, so both are linked.
COPY --chmod=0644 tools/python/yq/requirements.txt /tmp/requirements-yq.txt
COPY --chmod=0644 tools/python/semgrep/requirements.txt /tmp/requirements-semgrep.txt
RUN for tool in yq semgrep; do \
        python3 -m venv "/opt/$tool" \
        && "/opt/$tool/bin/pip" install --no-cache-dir --no-deps --require-hashes --only-binary=:all: \
            -r "/tmp/requirements-$tool.txt" \
        && "/opt/$tool/bin/pip" uninstall -y pip \
        || exit 1; \
    done \
    && ln -s /opt/yq/bin/yq /opt/yq/bin/xq /opt/yq/bin/tomlq /opt/semgrep/bin/semgrep /opt/semgrep/bin/pysemgrep \
        /usr/local/bin/ \
    && rm /tmp/requirements-yq.txt /tmp/requirements-semgrep.txt

# Bring in Node.js and npm from the official Node image instead of an apt-installed version.
COPY --from=node-source /usr/local/bin/node /usr/local/bin/node
COPY --from=node-source /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm && \
    ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

ENV NODE_EXTRA_CA_CERTS=/usr/local/share/ca-certificates/bit-proxy-ca.crt

# Secret scanner, from the official image (stage betterleaks-source above). Used offline: the validation of the
# findings against the services that issued the secrets is only enabled by a flag, never used (README, "Secret
# scanner").
COPY --from=betterleaks-source --chmod=0755 /usr/bin/betterleaks /usr/local/bin/betterleaks

# Linter of the Dockerfiles, from the official image (stage hadolint-source above).
COPY --from=hadolint-source --chmod=0755 /bin/hadolint /usr/local/bin/hadolint

# Claude Code CLI itself — the agent running in this container. Installed in its own npm prefix, the only
# folder of the image made writable for the container user (--user $(id -u):$(id -g)), so that it can update
# itself at run time (entrypoint.sh, and its own automatic update) while /usr/local stays owned by root. Its
# bin folder comes last in the PATH, so that a file written there can't shadow a system command. Its version isn't
# pinned: Claude Code updates itself anyway.
# hadolint ignore=DL3016
RUN npm install -g --prefix /opt/claude-code @anthropic-ai/claude-code \
    && chmod -R a+rwX /opt/claude-code
ENV PATH=$PATH:/opt/claude-code/bin
# Browser cache of Puppeteer, outside /root: /root is replaced at run time by the mounted slot home,
# which would hide the chrome-headless-shell downloaded below. Also read at run time to find it.
ENV PUPPETEER_CACHE_DIR=/opt/puppeteer
# npm tools, installed with npm ci from a lock with the version and integrity hash of every package
# (tools/npm/package-lock.json):
# - @ast-grep/cli (`ast-grep`, `sg`): structural code search across C#/TypeScript, matches syntax rather than text
# - @mermaid-js/mermaid-cli (`mmdc`): renders Mermaid diagram code to PNG/SVG/PDF. Its install script downloads
#   chrome-headless-shell (Puppeteer), so the install scripts run. The browser is the only download of the image
#   without a hash check: its version is set by the version of Puppeteer in the lock, and it comes from the storage
#   of Google over HTTPS (README, "Dependencies").
# - json5: prints plain JSON from a JSON file with comments and a BOM (e.g. the backend appsettings.json), for jq
# The folder is created first: a folder created by COPY --chmod takes the mode of the files (0644, which the user of the
# container can't enter).
RUN install -d -m 0755 /opt/agent-tools
COPY --chmod=0644 tools/npm/package.json tools/npm/package-lock.json /opt/agent-tools/
RUN npm ci --prefix /opt/agent-tools --omit=dev --no-audit --no-fund \
    && ln -s /opt/agent-tools/node_modules/.bin/ast-grep /opt/agent-tools/node_modules/.bin/sg \
        /opt/agent-tools/node_modules/.bin/mmdc /opt/agent-tools/node_modules/.bin/json5 /usr/local/bin/
# Smoke test of the tools above, as an unprivileged user (the container runs with the account of the person).
RUN setpriv --reuid=65534 --regid=65534 --clear-groups env HOME=/tmp SEMGREP_ENABLE_VERSION_CHECK=0 sh -ec ' \
        yq --version; xq --version; tomlq --version; semgrep --version; \
        ast-grep --version; sg --version; mmdc --version; json5 --version; betterleaks version; hadolint --version' >/dev/null
# Global npm prefix at run time, after the installs above: `npm install -g` and `npm update -g`, used by
# the self-update of Claude Code, write into /opt/claude-code instead of /usr/local.
ENV NPM_CONFIG_PREFIX=/opt/claude-code

# Notifications of the agent (see notifications/ and README); speech only so far: queues a text for the
# speech relay on the WSL host.
COPY notifications/agent-notify /usr/local/bin/agent-notify
RUN chmod +x /usr/local/bin/agent-notify

# Hooks of the dev profile for several agents running at the same time (see hooks/ and README): tells a
# running agent about the memories saved by the others, and refuses the shell commands that write into
# the memory folder.
COPY hooks/agent-memory-sync hooks/agent-memory-guard /usr/local/bin/
RUN chmod +x /usr/local/bin/agent-memory-sync /usr/local/bin/agent-memory-guard

# Clients of the secret broker and of the MCP gateway (see broker/ and README, "Secret broker", "MCP gateway"): a Git
# credential helper, a wrapper of gh placed before /usr/bin/gh in the PATH, and mcp-call, which calls a tool of an MCP
# server from a script. Without BROKER_URL (e.g. in a build container), the Git helper and the gh wrapper leave Git and
# gh as they are. The broker, the gateway and the MCP servers themselves run from the service images
# (services/Dockerfile).
COPY --chmod=0755 broker/git_credential_broker.py broker/mcp_call.py /opt/claude-agent/broker/
COPY --chmod=0755 broker/gh /usr/local/bin/gh
RUN ln -s /opt/claude-agent/broker/git_credential_broker.py /usr/local/bin/git-credential-broker \
    && ln -s /opt/claude-agent/broker/mcp_call.py /usr/local/bin/mcp-call

# Container entrypoint script.
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]

# .NET build hygiene and telemetry opt-out.
ENV DOTNET_NOLOGO=1
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1
ENV NUGET_CERT_REVOCATION_MODE=offline
# Point Python/requests and OpenSSL-based tooling at the system CA bundle (includes the
# corporate proxy certs installed above).
ENV REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
ENV SSL_CERT_DIR=/etc/ssl/certs
# SoX records through PulseAudio: the container has no ALSA device, which SoX would use otherwise.
ENV AUDIODRIVER=pulseaudio

# Git safety and default authorship for commits made by the agent.
RUN git config --system --add safe.directory /backend && \
    git config --system core.fileMode false && \
    git config --system worktree.useRelativePaths true && \
    git config --system user.name "Claude Agent" && \
    git config --system user.email "claude-agent@spiges.local"

# Git tokens from the secret broker: the settings are written at startup by entrypoint.sh into
# /tmp/gitconfig-broker, only in a container that has a broker (BROKER_URL), so that a container of this image
# without broker (e.g. a build container) keeps its own Git settings. A missing file is ignored by Git.
RUN git config --system include.path /tmp/gitconfig-broker

# Per-server authorship, each applied only to repositories whose remote is on that server:
# - Azure DevOps Server: the person's own agent identity (DEVOPS_COMMIT_NAME/EMAIL, .env)
# - GitHub: the person's GitHub agent account identity (GITHUB_COMMIT_NAME/EMAIL, .env)
# - Bitbucket Data Center: the person's own agent identity (BITBUCKET_COMMIT_NAME/EMAIL, .env)
# The included files are generated at startup by entrypoint.sh, which also refuses to start when
# a required variable is missing. The default authorship above only remains for other servers.
RUN git config --system includeIf."hasconfig:remote.*.url:https://devops-server.admin.ch/**".path /tmp/gitconfig-devops && \
    git config --system includeIf."hasconfig:remote.*.url:https://github.com/**".path /tmp/gitconfig-github && \
    git config --system includeIf."hasconfig:remote.*.url:https://bitbucket.bit.admin.ch/**".path /tmp/gitconfig-bitbucket

WORKDIR /workspace
