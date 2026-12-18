# Revalidação de prontidão pessoal — 2026-12-08

## Escopo e resultado

Auditoria somente de leitura do serviço Central Quant/Falcon e regressões locais offline. Nenhuma configuração, dado persistente, chave Redis, latch, controle de trading ou deploy foi alterado nesta verificação.

Resultado: o C3 distribuído continua sem necessidade demonstrada para a topologia pessoal observada e deve permanecer preservado/dormente. A proteção HTTP pública observada está ativa nas rotas verificadas. A prontidão PAPER continua **não comprovada**: a última leitura do operador, de 2026-12-07, retornou arquivos PAPER ausentes e reconciliação Falcon necessária. A leitura não foi repetida após o deploy de 2026-12-08, porque o canal disponível do Render é observabilidade read-only e o Shell é terminal; não automatizei o terminal nem acessei credenciais.

## Identidade e preservação do checkout

- Checkout: `cq-falcon-sanitized-release-20261203`.
- Branch: `codex/personal-falcon-safe-release-20261203`.
- HEAD: `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`.
- Alterações pré-existentes preservadas: modificações em `tests/run_falcon_pilot_minimal_offline.py`, `tests/test_falcon_lifecycle_observation_projection.py` e `tests/test_falcon_signal_identity_v2_7a_1.py`; documentos não rastreados anteriores também foram mantidos.
- Esta revalidação e `FALCON_PAPER_NEW_EPOCH_PREPARATION_20261208.md` são novos documentos não rastreados; não alterei os testes modificados pelo operador.

## Evidência C3: manter dormente

Render MCP, workspace Central Quant, consultado em 2026-12-08:

- Um serviço web `central-robos-bingx`, uma instância Standard, disco persistente de 4 GB em `/data`, `autoDeploy=off`, health check `/healthz`.
- Deploy Live `dep-dcbkmv59fdbs73btf8cg`, SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; coincide com HEAD local.
- Reconsulta em 2026-12-08 04:32 UTC confirmou o mesmo service/commit, `autoDeploy=off`, plano Standard, uma instância, disco `/data` de 4 GB e health check `/healthz`.
- Log do boot às `00:15:05Z`: master PID 72, `Using worker: gthread`, um worker PID 73. `gunicorn.conf.py` correspondente define `workers=1`, `threads=16`, `preload_app=False` e falha se a configuração não mantiver um worker.
- `trade_registry.py` usa `threading.RLock()` compartilhado como `_lock`; `save_registry()` faz replace atômico sob esse lock. Caminhos revisados em `main.py` obtêm o mesmo lock via `_trpsf_v1_registry_lock()` e envolvem as mutações com o seam C3 dormente.
- Startup tem guarda `CENTRAL_RUNTIME_LOCK`/`CENTRAL_RUNTIME_STARTED`; loops específicos usam file locks locais. A instalação da coordenação C3 de writers é `enabled=False`; o seam rejeita ativação por instalação dormente e a recuperação de startup permanece adiada por default-off.
- Inventário histórico no próprio código/testes reconhece 19 callsites diretos como writers registrados. Esse número representa callsites, não 19 atores simultâneos.

Revalidação cruzada executada em 2026-12-08 no ambiente offline preexistente `cq-personal-py311-20261106` (Python 3.11.9, pytest 9.1.1, `ccxt 4.5.88`). Não instalei dependências. Os modos do runner bloqueiam rede, DNS, HTTP, subprocessos, leitura de `.env` e usam storage temporário:

- `--personal-http-auth`: 253 passaram em 22,40 s.
- `--registry-writers`: 102 passaram em 29,39 s.
- `--registry-lock-audit`: 1 passou, 101 selecionados fora, em 14,30 s.
- `--c3-dormant-startup`: 24 passaram e 3 subtests passaram em 39,74 s.
- `--trading-mode-defaults`: 9 passaram em 10,27 s.
- `--falcon-signal-identity`: 21 passaram em 4,39 s.
- `--broker-account-entry-capacity`: 10 passaram em 2,12 s.
- `--entry-fill-stop`: 39 passaram em 3,19 s.
- `--close-reconciliation`: 115 passaram em 5,35 s. No Python 3.14 padrão, essa coleta falha por `ccxt` ausente; a venv 3.11 preexistente já possuía a dependência.
- `tests/test_falcon_paper_epoch_registry_offline.py`: a suíte base de 21 passou em Python 3.11.9 e Python 3.14.5. Após ampliar o contrato para 26 testes, reexecutei em Python 3.11.9: 26 passaram. Os novos casos exigem manifesto `ACTIVE` para formar contexto ativo, validam paths/chaves isolados e recusam interlocks globais. A suíte bloqueia conexões de socket e grava apenas em `tmp_path`; a venv Python 3.11 foi executada sem `-I` porque esse modo remove o checkout do `sys.path`.
- `git diff --check`: sem erro na verificação.

Interpretação: a configuração pessoal atual tem um writer process e as mutações conhecidas são serializadas pelo lock local; não há prova de segundo serviço/processo escritor no workspace. C3 remoto adicionaria dependência operacional sem necessidade observada. Reabrir apenas com evidência concreta de mais de um processo/worker/instância, segundo serviço/operador gravando no mesmo Registry, ou backend compartilhado que escape ao lock local. A conclusão não elimina writers manuais/externos ainda não observados.

## Acesso público e estado do serviço

GETs anônimos atuais, sem enviar credenciais:

| Rota | HTTP | Leitura |
|---|---:|---|
| `/healthz` | 200 | Liveness mínimo público esperado |
| `/livestatus` | 401 | Protegida |
| `/` | 401 | Protegida |
| `/paper_integrated/health` | 401 | Protegida |
| `/execution/health` | 401 | Protegida |
| `/api/health` | 401 | Protegida |

As rotas cobertas ainda são uma amostra, não prova de que toda rota do aplicativo está protegida. Logs Render consultados até 04:32 UTC mostram requests periódicas para `/healthz` com HTTP 200 e latência de 3–91 ms após o deploy. `/livestatus` teve três requests anônimas com HTTP 401; isso comprova o bloqueio sem credencial, não uma autenticação válida. Houve um request 502 para `/` às 00:15:22Z, no instante do deploy; não há evidência aqui de recorrência. Filtros de log de aplicação por `PAPER_STATE_FILES_MISSING` e `FALCON_PAPER_RECONCILIATION` não retornaram registros, o que não substitui health autenticado. O teste HTTP direto pelo navegador integrado não conseguiu acessar os endpoints e não foi repetido.

Métricas recentes consultadas: contagem de instâncias permaneceu 1; memória aproximadamente 0,68–0,80 GiB; amostras de p95 HTTP para 200 aproximadamente 3–4 ms. Os logs de request 502 retornados pelo histórico são coincidentes com horários de deploy/rollout ou probes externos; não os tratei como erro interno confirmado.

## Bloqueio operacional PAPER

Última saída de Shell fornecida pelo operador (2026-12-07 16:41 BRT): `admission_ready=false`, `admission_status=PAPER_STATE_FILES_MISSING`, `state_files_present=false`, `state_files_valid=false`, contagens `null`, `falcon_reconciliation_required=true` e latch V1 válido com reconciliação necessária. A leitura da noite de 7/dez também relatou `FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY`. Esse estado continua sem confirmação atual: Render MCP não oferece Shell interativo, e não li credenciais para tentar a rota autenticada.

Esses valores são históricos desde o último deploy. Não há leitura atual autenticada neste relatório. Não criar arquivos vazios, não remover/editar latch e não habilitar PAPER por inferência. A preparação do epoch continua apenas documental: estado Falcon também usa Redis/Upstash; falta inventário completo e implementação/teste de namespace único para Redis, ledger, lifecycle, outcomes, registry e health. O epoch não foi criado, ativado ou publicado.

## Limite de LIVE

Os controles reportados pelo operador em 2026-12-07 eram `ENABLE_REAL_TRADING=false`, `BROKER_DRY_RUN=true`, `FALCON_MODE=PAPER`; não foram reconsultados hoje e nenhum foi alterado nesta verificação. Não foi enviada ordem. Uma regressão anterior havia reproduzido duas identidades simultâneas passando pelo snapshot de posições; o HEAD atual já contém `account_entry_capacity.py`, que reserva capacidade com lock de thread + arquivo persistente antes do único limite `exchange.create_order()` para role `ENTRY`. Exige snapshots válidos de posições e ordens abertas (incluindo TWAP); resultado incerto permanece reservado até evidência terminal/reconciliação. Essa reserva local não é atomicidade da BingX: uma ordem manual/out-of-band pode surgir depois do snapshot e não participa do lock.

Validações atuais do HEAD, offline, com storage/cliente sintéticos e bloqueio de rede pelo runner:

- WSL/Linux `--account-entry-capacity`: 21 passaram, incluindo disputa entre processos via lock de arquivo.
- Windows `--broker-account-entry-capacity`: 10 passaram.
- `--entry-fill-stop`: 39 passaram.
- No Python 3.14 padrão, `--close-reconciliation` não coleta porque `broker.py` importa `ccxt`, ausente nesse interpretador (`ModuleNotFoundError`). A suíte foi então executada com sucesso no ambiente offline preexistente de Python 3.11 acima. Não instalei dependências nem habilitei rede.

Essas evidências cobrem o contrato local e os cenários fake, não uma integração/ciclo de vida da conta BingX, nem uma ordem real. Portanto não habilitar LIVE; falta validação operacional read-only recente de posições/ordens da conta e confirmar uma janela sem intervenção manual/externa durante qualquer piloto. Nenhum controle foi alterado.

## Próximo passo mínimo

No Shell do serviço Render `central-robos-bingx`, executar apenas a leitura sanitizada de health PAPER e latch e compartilhar a saída sem segredos/IDs/hashes. Em seguida completar o inventário estático das chaves Redis e integrar/testar todos os leitores/escritores do novo epoch sem ativá-lo. A segurança do endpoint autenticado válido permanece pendente após o deploy atual; pode ser testada do Shell sem revelar credenciais, imprimindo somente o código HTTP.

```python
import json, os
from pathlib import Path
from paper_executor_integrated import paper_integrated_health
from paper_state_storage import paper_data_mount_verified, paper_file_exists, read_paper_text

h = paper_integrated_health()
keys = ("generated_at", "ok", "admission_ready", "admission_status", "data_mount_verified",
        "state_files_status", "state_files_present", "state_files_valid", "open_positions",
        "closed_positions", "pending_outcome", "seen_count", "falcon_reconciliation_required",
        "falcon_reconciliation_status")
print("paper_health=", {k: h.get(k) for k in keys})
p = Path(os.getenv("CENTRAL_DATA_DIR") or os.getenv("DATA_DIR") or "/data") / "falcon_paper_persistence_reconciliation.json"
if not paper_data_mount_verified(p):
    print("latch_status=UNKNOWN_MOUNT")
elif not paper_file_exists(p):
    print("latch_present=False")
else:
    try:
        d = json.loads(read_paper_text(p, encoding="utf-8", max_bytes=16384))
        r = d.get("reason", "")
        print("latch_summary=", {"json_valid": isinstance(d, dict),
            "version_ok": isinstance(d, dict) and d.get("version") == "FALCON_PAPER_PERSISTENCE_LATCH_V1",
            "reconciliation_required": isinstance(d, dict) and d.get("reconciliation_required") is True,
            "reason_category": "accepted_signal_reconciliation" if isinstance(r, str) and r.startswith("FALCON_ACCEPTED_SIGNAL_RECONCILIATION_REQUIRED") else "other_or_empty"})
    except Exception as exc:
        print("latch_status=READ_ERROR", "error_type=" + type(exc).__name__)
```

Sem ler ou compartilhar `reason` integral, IDs, hashes, variáveis de ambiente ou credenciais.

## Reexecução local de segurança — 2026-12-08

Após confirmar o checkout/HEAD (`codex/personal-falcon-safe-release-20261203`, `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`) e preservar todo o estado dirty, reexecutei localmente:

- `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-http-auth`: 253 passed.
- `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --registry-lock-audit`: 1 passed, 101 deselected.
- `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --registry-writers`: 102 passed.
- `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --c3-dormant-startup`: 24 passed e 3 subtests.
- `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --trading-mode-defaults`: 9 passed.

Inspeção estática confirmou que a autenticação está registrada em `app.before_request` e cobre todos os handlers/aliases, exceto o GET `/healthz` sem query (liveness). Outro `before_request` barra intenção de mutação por GET/HEAD. A inspeção não iniciou Flask nem fez rede. Os testes validam a política local, mas não substituem uma leitura atual autenticada no serviço.

O runner de writers confirma o conjunto estrutural enumerado (102 testes), não que este seja o total possível; o modo lock selecionou um caso. A configuração local `gunicorn.conf.py` fixa um worker e threads, com locks in-process. Isso não comprova que não exista processo/serviço externo escrevendo no Registry remoto. Com a evidência disponível, C3 continua dormente e não há justificativa concreta para acrescentar signer distribuído ao caminho de ordens.

Estes são testes offline com harness isolado. Nenhuma chamada ou escrita em Render/Upstash, alteração de flags, deploy ou ordem foi feita. A prontidão operacional, o estado PAPER persistente e a configuração remota de writers não foram revalidados nesta etapa.

### Revalidação do ciclo pessoal fail-closed

Primeira execução de `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-lifecycle-no-ccxt` concluiu com 774 passed, 1 skipped e 6 falhas no helper de leitura Redis Falcon. Todas eram `NameError` no fixture que compila apenas funções AST: ele não injetava os símbolos de configuração do epoch, que existem no módulo em execução. Corrigi o fixture em `tests/test_falcon_positions_read_fail_closed_v1.py` para fornecer os defaults de epoch, capturar leituras Redis e cobrir que autoridade inválida bloqueia a chave legada antes de qualquer acesso. O teste focado passou (7 passed). A repetição integral concluiu com **781 passed, 1 skipped**, em 661,55 s. Não alterei a lógica de runtime para esconder a falha; a suíte agora cobre explicitamente o novo contrato de bloqueio.

### Reconsulta Render somente leitura — 2026-12-08 09:20 UTC

- Workspace `Central Quant`; serviço `central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`), plano Standard, 1 instância, disco persistente de 4 GB em `/data`, health check `/healthz`, auto-deploy Off. Start command reportado: `GUNICORN_CMD_ARGS='' gunicorn -c gunicorn.conf.py central_wsgi:app`.
- Deploy Live `dep-dcbkmv59fdbs73btf8cg` aponta para `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, igual ao HEAD local. O checkout, porém, permanece dirty; portanto o código modificado e não commitado deste preparo — inclusive o roteamento de eventos PAPER por epoch — não está nesse deploy.
- GET público `/healthz`: HTTP 200 e resposta mínima `HTTP_LIVE`. GET sem autenticação para `/livestatus` e `/paper_integrated/health`: HTTP 401. Não foi feita consulta autenticada nesta revalidação, nem foram lidos valores de variáveis/secrets.
- Logs de erro após o deploy, no intervalo consultado até 09:20 UTC: nenhum resultado. A janela de métricas de uma hora mostrou 1 instância e memória de aproximadamente 0,72–0,89 GiB; isso é telemetria superficial, não atestado de saúde PAPER.
- Foram confirmados nomes de variáveis relevantes, não seus valores. As flags e a autenticação não foram revalidadas por seus valores; não inferir segurança pela mera presença das variáveis.
- A quota/uso atual de build pipeline não foi consultada; nenhuma ação de build, deploy, configuração, Redis/Upstash ou Trading foi executada nesta reconsulta. Custo de eventual deploy, portanto, não está confirmado.

Conclusão operacional: a release remota identificada não inclui as alterações locais dirty. PAPER segue bloqueado até integração de epoch validada, leitura autenticada recente de saúde/latch e preparação de armazenamento sem apagar histórico. C3 permanece dormente: a configuração observada tem uma instância, e o Gunicorn versionado usa um worker; não há evidência concreta que justifique signer distribuído no caminho crítico. Inventário de writers externos continua incompleto, portanto a conclusão é limitada ao que foi inspecionado.

### Revalidação final local e observabilidade read-only — 2026-12-08 18:51 UTC

Antes de registrar os resultados, confirmei novamente branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e status dirty/untracked; nenhum arquivo preexistente foi descartado ou sobrescrito. Reexecutei os testes locais isolados: `--falcon-paper-epoch` **69 passed**; `--falcon-paper-epoch-integration` **2 passed, 172 deselected**; `--paper-executor-idempotency` **68 passed e 15 subtests**. `git -c core.whitespace=cr-at-eol diff --check` passou.

Render read-only confirmou o deploy mais recente `dep-dcbkmv59fdbs73btf8cg` em estado `live`, no mesmo SHA do HEAD (`1ecfa8a...`). Métricas entre 17:45 e 18:45 UTC mostraram 1 instância em todas as amostras, CPU de 0,36–0,53 vCPU e memória de aproximadamente 0,80–0,94 GB. Isso não cobre o código local dirty, saúde PAPER, estado persistente, controles do modo ou custo de novo build/deploy.

Nenhuma variável ou segredo foi lido; nenhuma chamada HTTP foi feita ao serviço nesta etapa. Não houve build/deploy, gravação no Render/Redis/Upstash, criação ou ativação de epoch, mudança de controles ou ordem. Billing atual/custo zero continua sem comprovação; portanto as alterações permanecem locais e PAPER não está liberado.

### Inventário de nomes de variáveis do serviço — 2026-12-08 18:55 UTC

O Render MCP retornou 163 nomes de variáveis diretamente vinculadas ao serviço, sem valores. Os nomes dos seis controles de modo e das credenciais pessoais estão presentes; os seletores `CENTRAL_FALCON_PAPER_EPOCH_ID` e `CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT` não aparecem entre as variáveis diretas. A API informa que variáveis herdadas de Environment Groups não entram nesse inventário, então não concluir ausência total sem verificar os grupos vinculados. Nenhum valor foi solicitado ou lido.

A tentativa de abrir a interface Render para conferir Billing falhou na inicialização da automação de navegador; nenhum clique ou comando foi executado. Não há ferramenta Render Billing na integração disponível. O custo de build/deploy permanece desconhecido e a publicação segue suspensa.

### Revalidação da autenticação HTTP — 2026-12-08 19:09 UTC

Após a regressão local de TP50 e a suíte integrada PAPER, reexecutei `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-http-auth`: **253 passed em 108,84 s**. O runner usa barreiras offline; o caso cobre o gate Flask, métodos/aliases, credencial ausente/incorreta/correta com fixtures sintéticas, exceção pública de liveness e rotas de operação relevantes. Nenhuma credencial real foi lida ou usada e nenhum endpoint de produção foi chamado. Isso valida a política do código local, não a release remota nem a configuração efetiva atual.

O conjunto de broker `..\.offline-envs\cq-ccxt-4.5.88\Scripts\python.exe -I tests/run_falcon_pilot_minimal_offline.py --entry-fill-stop` também passou: **39 passed em 2,88 s**, usando o ambiente preexistente, sem instalar dependências ou acessar uma exchange. Ele cobre fixtures de entrada/fill/stop; não substitui uma execução de demonstração real nem comprova integração de produção.

### Revalidação ampla de execução e recuperação — 2026-12-08 19:29 UTC

Executei `..\.offline-envs\cq-ccxt-4.5.88\Scripts\python.exe -I tests/run_falcon_pilot_minimal_offline.py --personal-execution-safety`: **540 passed em 1.097,69 s**. O conjunto cobre preflight, contenção por falha de stop inicial, entrada/fill/stop, leitura fail-closed de posições, disaster-stop, rotas protegidas e reconciliação de fechamento. O runner bloqueia rede/subprocessos/`.env` e usa fixtures/armazenamento temporário; nenhuma ordem ou consulta a exchange ocorreu. Isto não comprova preflight recente no Render nem continuidade em produção.

`py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --trading-mode-defaults` passou: **9 passed em 37,73 s**. O teste verifica defaults/contratos locais das flags; não consulta valores configurados no ambiente de produção e não altera nenhum controle.

Leitura read-only adicional de `get_service` confirmou serviço `central-robos-bingx`, branch `codex/prod-wsgi-20261125`, plano Standard, Oregon, uma instância, disco `/data` de 4 GB, health `/healthz`, build `pip install -r requirements.txt` e start `GUNICORN_CMD_ARGS='' gunicorn -c gunicorn.conf.py central_wsgi:app`. O payload não expõe vínculo de Environment Groups. Logo, a ausência dos dois seletores na lista de nomes diretos continua inconclusiva para grupos; a integração não tem leitor de Billing nem de grupos vinculados.

### Auditoria de necessidade do C3 — continuação 2026-12-08

Confirmei novamente o inventário estrutural no código/testes: 11 pontos de escrita nomeados em `main.py` e 8 APIs de escrita do `trade_registry` (19 entradas no total). Esse número conta caminhos/funções cobertos, não processos, instâncias ou operadores simultâneos. O teste `--registry-writers` passou com **102 testes**; a verificação de lock selecionada passou com **1 teste**; `--c3-dormant-startup` passou com **24 testes e 3 subtests**. Estes testes usam inspeção/fixtures locais e não acessam AWS, Render ou Upstash.

Comparação operacional disponível: o Render foi observado com uma instância e Gunicorn configurado com um worker e 16 threads; assim, concorrência dentro do processo é possível, mas os locks locais e o teste de corrida PAPER cobrem esse caso. Não há evidência coletada de um segundo processo/serviço gravando simultaneamente nesses mesmos estados. Também não foi possível inventariar writers herdados/externos, portanto não afirmo que não existam. Com o que foi comprovado, não há necessidade demonstrada de signer/coordenação distribuída no caminho crítico pessoal; C3 permanece dormente. Uma nova evidência de writer independente ou mudança para múltiplos workers/instâncias exigiria nova auditoria.

Antes de registrar o resultado, confirmei branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e worktree dirty/untracked. Todos os arquivos e alterações foram preservados. Nenhuma flag LIVE, variável/secreto, deploy, commit, push, estado remoto ou ordem foi alterado.

### Nova reexecução offline — continuação

No mesmo checkout, executei `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-lifecycle-no-ccxt`: **783 passed, 1 skipped em 847,00 s**. O comando terminou com exit code 0. Reexecutei também `tests/test_falcon_paper_epoch_registry_offline.py` e `tests/test_falcon_paper_epoch_sizing_offline.py`: **71 passed**; a integração `--falcon-paper-epoch-integration`: **2 passed, 172 deselected**. Os testes locais usam fixtures/harness offline; não consultam conta, exchange, Render, Redis ou Upstash e não comprovam runtime contínuo.

O estado após os testes continua na branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, com as mesmas modificações e arquivos não rastreados preexistentes. Nenhum arquivo de código foi alterado nesta reexecução; foi acrescentado apenas este registro local. PAPER/epoch continuam inativos, o latch histórico permanece sem reconciliação, e LIVE não foi habilitado.

### Suítes adicionais de segurança pessoal — continuação

Reexecutei `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-safety-no-ccxt`: **400 passed em 1.042,54 s**, exit code 0; e no venv offline preexistente `..\.offline-envs\cq-ccxt-4.5.88`, `--entry-fill-stop`: **39 passed em 2,64 s**. Nenhuma dependência foi instalada e não houve chamada a exchange ou envio de ordem. São provas de código local com fixtures/harness, não uma conta VST Demo nem o runtime Render.

Após essas execuções, o HEAD permanece `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; as mesmas alterações e arquivos não rastreados foram preservados. `git -c core.whitespace=cr-at-eol diff --check` terminou sem apontar problemas. Nenhuma ação externa, leitura de segredo, mudança de modo, deploy, commit ou push ocorreu.

### Monitoramento Render somente leitura — 2026-12-08 20:23 UTC

Confirmei o workspace `Central Quant` e o serviço `central-robos-bingx`. Continua Standard, uma instância, disco persistente `/data` de 4 GB, Auto-Deploy Off e health check `/healthz`. O deploy mais recente segue `live` no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, que corresponde ao HEAD, não às alterações locais ainda não commitadas. As métricas disponíveis até 20:22 UTC mostraram uma instância, CPU de aproximadamente 0,24–0,49 vCPU, memória de 0,70–0,89 GiB e p95 HTTP de até 1,658 s nesse recorte; isso é telemetria superficial, não teste funcional PAPER.

A consulta de logs de erro retornou seis respostas 502 para `/` ou `/healthz`, nos horários de conclusão de deploy observados entre 2 e 8/dez; a mais recente foi 8/dez às 00:15 UTC. Essa correlação não identifica a causa nem comprova ausência de outros erros fora do resultado consultado. Não fiz request HTTP direto nesta etapa: a captura de Billing fornecida em 7/dez mostrava banda acima da franquia incluída, e o custo incremental do tráfego não foi confirmado. Também não fiz leitura autenticada do health PAPER porque a integração Render não oferece Shell e não usei nem revelei credenciais.

O monitoramento foi somente leitura; nenhum restart, build, deploy, configuração, acesso a `/data`, Upstash ou ordem ocorreu. O feedback foi enviado ao Render sobre o resultado útil das ferramentas de leitura. A checagem remota do PAPER e o custo atual continuam pendentes.

### Revisão do gate HTTP pessoal — continuação

Revisão local de `main.py`: autenticação Basic global é executada antes das rotas; a única exceção pública é `GET /healthz` sem query e sem payload, após as rejeições de Origin/Referer. O middleware seguinte bloqueia mutações acionadas via GET/HEAD. Não encontrei desvio de autenticação na enumeração das rotas revisadas. Revalidação `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-http-auth`: **253 passed em 104,74 s**. O teste é local/offline; não prova credenciais, controles ou health atuais do Render.

A consulta Render desta continuação confirmou novamente o deploy `live` em `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; as alterações locais não estão publicadas. Não há ferramenta Render de Billing nesta sessão. A tentativa de usar UI assistida falhou na inicialização antes de selecionar ou interagir com janela. Não houve acesso ao navegador, mudança de serviço, ordem ou modificação de controle. O custo continua sem confirmação; portanto, push/deploy permanecem suspensos.

### Inventário seguro de nomes de variáveis — continuação

O leitor Render de variáveis confirmou apenas nomes de chaves diretas, sem retornar valores. Entre os nomes relevantes constam `ENABLE_REAL_TRADING`, `BROKER_DRY_RUN`, `FALCON_MODE`, `CENTRAL_PAPER_EXECUTION_ENABLED`, `CENTRAL_REAL_EXECUTION_ENABLED` e `CENTRAL_REAL_PILOT_ENABLED`. Não aparecem como variáveis diretas `CENTRAL_FALCON_PAPER_EPOCH_ID` nem `CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT`. O próprio leitor exclui variáveis oriundas de Environment Groups, e a integração não expõe os grupos vinculados; portanto não concluo que esses seletores estejam ausentes do ambiente efetivo. Nenhum valor, segredo ou grupo foi lido. Para determinar valores operacionais ainda é necessário um readback sanitizado em Shell/health autenticado, após um caminho de deploy financeiramente autorizado.

### Continuação local e readback de metadados Render — 2026-12-08 20:57 UTC

Antes desta rodada, confirmei branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e o worktree dirty/untracked; preservei todos os arquivos. A execução direta `py -3.14 -I -m pytest` dos módulos novos falhou somente na coleta, porque o modo isolado não põe a raiz do checkout em `sys.path`. A repetição com o runner isolado do projeto passou: `--falcon-paper-epoch` **71 passed em 1,76 s** e `--falcon-paper-epoch-integration` **2 passed, 172 deselected em 1,23 s**. `git -c core.whitespace=cr-at-eol diff --check` passou. O sizing continua sendo `10 USDT` simulados por entrada no código local; nenhuma variável externa foi configurada.

Render somente leitura confirmou que `central-robos-bingx` continua ativo no plano Standard, uma instância, disco `/data` de 4 GB, Auto-Deploy Off, health `/healthz` e allowlist pública `0.0.0.0/0`. O deploy Live mais recente é `dep-dcbkmv59fdbs73btf8cg`, commit `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; corresponde ao HEAD, mas não inclui as modificações locais. Não li variáveis, secrets, Shell, estado de `/data` ou Redis; não fiz requests, build, restart, deploy, commit, push, mudanças de modo ou ordens. A integração disponível não oferece leitura de Environment Groups vinculados nem Billing, de modo que seletores efetivos e custo de publicar continuam não verificados. O epoch permanece inativo e PAPER sem liberação operacional.

A tentativa adicional de iniciar a leitura da UI com Computer Use falhou antes de listar janelas, com `failed to write kernel assets: The system cannot find the path specified`; não houve clique nem interação. Isso confirma a limitação do canal de UI, não uma falha do serviço Render.

### Reexecução de idempotência e ciclo PAPER — continuação

Após reconfirmar branch/HEAD/status, executei `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --paper-executor-idempotency`: **68 passed e 15 subtests em 3,37 s**, exit code 0. O runner usa armazenamento temporário e barreiras de rede; esta execução valida o contrato local do executor PAPER, inclusive cenários de epoch, lifecycle e outcome cobertos pelo grupo, mas não valida o `/data`, Redis ou o processo Render ativo.

Tentei também obter o Billing visível pelo navegador usando a superfície CUA; a inicialização falhou antes de listar as janelas, com o mesmo erro de kernel (`failed to write kernel assets: The system cannot find the path specified`). Nenhuma aba foi lida ou alterada. Assim, o Billing atual continua sem evidência e nenhuma publicação foi tentada.

### Regressão ampla integrada atual — continuação

Reexecutei `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --paper-integrated-disk-guard-no-flask`: **380 passed, 13 skipped, 1 deselected e 15 subtests em 368,03 s**, exit code 0. Inspecionei o launcher usado: antes de importar pytest, ele bloqueia sockets/conexões, DNS, HTTP, subprocessos e leitura de `.env`; também define `CENTRAL_DATA_DIR`, `DATA_DIR`, `TRADE_REGISTRY_FILE` e shadow storage em `TemporaryDirectory`, e desabilita auto-start. A suíte atual cobre as regressões selecionadas de gestão Falcon, epoch/identidade, lifecycle, outcome, storage e guards de disco em fixture isolada. Isso não prova Linux `/data` no serviço, Redis/Upstash, feed, conta, integração Render nem prontidão de trading.

Após o teste, confirmei novamente branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e as mesmas modificações/arquivos não rastreados preservados. `git -c core.whitespace=cr-at-eol diff --check` passou. Nenhum código de runtime foi alterado nesta rodada; sem commit, push, deploy, mudança de ambiente, acesso a dados de produção ou ordens.

### Staging local explícito de novo epoch — continuação 2026-12-08

Adicionei `falcon_paper_epoch_staging.py` como ferramenta local explícita: o padrão CLI é somente preflight de leitura; `--apply` exige um alvo novo e um latch legado válido já `reconciliation_required=true`, cria os arquivos vazios da epoch em diretório isolado e grava o manifesto `PREPARED` por último. O manifesto registra o SHA-256 do latch legado sem alterá-lo, o commit de origem e o corte de candles; a história antiga fica marcada `QUARANTINED_UNRECONCILED`. Diretório existente, symlink, mount não verificado, latch ausente/inválido e parâmetros inválidos falham sem overwrite. Interrupção deixa evidência parcial preservada, sem manifesto final nem cleanup automático. O loader de produção exige `ACTIVE` e, portanto, recusa o resultado `PREPARED`.

O runner `tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch-staging` passou com **9 testes**; `--falcon-paper-epoch` passou com **71 testes** e `--falcon-paper-epoch-integration` com **2 passed, 172 deselected**. As fixtures usam armazenamento temporário e o runner bloqueia rede. `git -c core.whitespace=cr-at-eol diff --check` passou. Nenhum epoch foi criado em `/data`, nenhuma chave Redis/Upstash foi consultada ou escrita, e nenhuma configuração, modo, deploy, commit, push ou ordem foi alterada. Isto prepara uma ferramenta revisável; não é autorização nem evidência para ativar PAPER em produção.

### Revalidação read-only do serviço e teste da release exata — continuação 2026-12-08

Render confirma serviço `central-robos-bingx`, compute Standard, uma instância, disco `/data` de 4 GB, Auto-Deploy Off, health `/healthz` e allowlist `0.0.0.0/0`. O deploy `dep-dcbkmv59fdbs73btf8cg` está `live` no commit `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; `git ls-remote` confirmou a branch remota no mesmo SHA e o HEAD local também coincide. O checkout, porém, contém arquivos modificados e não rastreados: essa release não inclui as mudanças locais de epoch. Nos nomes diretos de variáveis não aparecem os seletores de epoch; Environment Groups não foram retornados, portanto a configuração herdada permanece desconhecida. Nenhum valor de variável ou segredo foi lido.

GET público sem credenciais: `/healthz` **200**, `/livestatus` **401** e `/paper_integrated/health` **401**. Métricas das últimas 24 h reportaram uma instância em todas as amostras; CPU e memória tiveram séries contínuas. Métrica de banda não é Billing consolidado: quota, valor de overage e custo de build/deploy continuam não confirmados, então não houve publicação. A leitura de métricas não certifica estado PAPER.

Extraí HEAD por `git archive` numa pasta temporária limpa e rodei nela o runner offline: `--personal-http-auth` **253 passed em 146,39 s**; `--personal-execution-safety` **524 passed em 1.042,70 s**. A suíte cobre fixtures e caminhos locais, não a conta/exchange nem integração de produção. Uma tentativa de remover a pasta temporária criada foi bloqueada antes da execução do comando; ela permanece em `%TEMP%` com nome `cq-live-head-2685a67c89364080b7b9dd69b217a4f6`. Checkout principal preservado em branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a...`; `git -c core.whitespace=cr-at-eol diff --check` passou. Nenhum write remoto, mudança de modo, ordem ou ativação foi feito.

### Repetição de testes PAPER/C3 após integração do staging — continuação 2026-12-08

No Python 3.14.5 disponível neste terminal, `tests/run_falcon_pilot_minimal_offline.py` passou em `--falcon-paper-epoch` (**71 passed**, 1,88 s), `--falcon-paper-epoch-staging` (**9 passed**, 0,48 s), `--falcon-paper-epoch-integration` (**2 passed, 172 deselected**, 1,19 s), `--registry-writers` (**102 passed**, 263,04 s), `--registry-lock-audit` (**1 passed, 101 deselected**, 90,14 s), `--c3-dormant-startup` (**24 passed, 3 subtests passed**, 484,16 s) e `--trading-mode-defaults` (**9 passed**, 34,09 s). O runner offline é a barreira de rede e as fixtures usam storage temporário. Os tempos longos em Python 3.14 não alteraram os resultados; a evidência anterior em Python 3.11 continua mais rápida.

O teste explícito confirma que, quando o ledger compartilhado legado falta, a prontidão global PAPER permanece falsa, enquanto uma epoch isolada só pode ficar pronta com seus próprios arquivos/latch válidos, reconciliação legada em quarentena e manager pronto. Isso é uma fronteira deliberada, não uma correção para mascarar `PAPER_STATE_FILES_MISSING` global. Para dimensionamento puramente simulado, recomendo começar com **10 USDT de notional por entrada PAPER**, valor default isolado e sobrescrevível somente pela variável específica PAPER; isso não é perda máxima, não representa capital LIVE e não habilita execução.

Após os testes, branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e o conjunto de modificações/arquivos não rastreados foram preservados. Nenhum código operacional foi alterado nesta continuação; sem commit, push, deploy, escrita em `/data`/Redis, mudança de variável ou ordem.

### Suíte completa de execução segura no candidato local — continuação 2026-12-08

No Python 3.11.9 da venv offline preexistente `cq-personal-py311-20261106`, `tests/run_falcon_pilot_minimal_offline.py --personal-execution-safety` passou com **540 testes em 412,12 s**, exit code 0. A autenticação e proteção HTTP também foi repetida no checkout atual com `--personal-http-auth`: **253 testes passaram em 105,87 s**. Ambos usam o runner com rede bloqueada e fixtures isoladas. Esses resultados são do candidato local atual e não mudam a evidência de que a release Render é apenas o SHA limpo `1ecfa8a...`.

O único arquivo alterado por esta continuação é este relatório não rastreado; os fontes e demais arquivos do operador permaneceram intactos. Sem commit, push, deploy ou mudança em produção. `/healthz` público continua sendo apenas liveness e os GETs anônimos 401 vistos anteriormente continuam sendo evidência parcial, não uma varredura de todos os endpoints externos.

Confirmei também por `list_services` somente leitura no workspace Central Quant: o resultado retornou apenas `central-robos-bingx` como web service (sem previews). Isso reforça, mas não prova a ausência de writers manuais/externos, a decisão de manter C3 distribuído dormente enquanto houver um único processo de serviço com locks locais.

### Regressão de storage e ciclo de posição — continuação 2026-12-08

No Python 3.11.9 offline, `--paper-integrated-disk-guard-no-flask` passou com **380 passed, 13 skipped, 1 deselected e 15 subtests** em 142,81 s. `--personal-lifecycle-completeness` passou com **939 testes** em 287,11 s. Os seletores incluem contenção de stop inicial/disaster stop, preenchimento, leitura de posições fail-closed, fechamento manual e reconciliação; são testes offline com fixtures, não ordens, fills ou evidência da conta/serviço em produção.

A tentativa de conferir Billing pela interface foi interrompida antes de selecionar janela: a inicialização do kernel da skill de controle do navegador falhou duas vezes com `failed to write kernel assets: The system cannot find the path specified`. Não naveguei nem alterei a interface. O Render MCP não oferece Billing; portanto minutos/quota/custo atual continuam desconhecidos e deploy não foi tentado.

### Matriz de conclusão — estado auditado em 2026-12-08

| Gate | Evidência atual | Resultado |
|---|---|---|
| Autenticação das rotas | Hook Flask global, exceção pública restrita a `/healthz`; 253 testes locais no candidato; `/livestatus` e `/paper_integrated/health` anônimos retornaram 401 no último check remoto | Coberto em código/teste; amostra remota, sem varredura de todas as rotas |
| C3 distribuído | 1 worker Gunicorn, 1 serviço no workspace, locks locais; suites writers/lock/startup passaram | Sem necessidade demonstrada; manter dormente. Writers manuais/externos não estão provados inexistentes |
| Código da release | Render Live `1ecfa8a...` igual ao HEAD; candidato possui mudanças locais modificadas e não rastreadas | Candidate ainda não está publicado |
| Epoch PAPER | Loader exige `ACTIVE`; preparação local produz apenas `PREPARED`; fixture integrada cobre scanner/executor/manager/lifecycle/outcome | Nenhum epoch ativo no Render; não limpar latch nem importar histórico |
| Health e modos atuais | Último Shell reportado pelo operador mostrou `PAPER_STATE_FILES_MISSING`, reconciliação requerida e PAPER-safe; é evidência anterior ao estado de release atual | Readback recente pós-release pendente |
| Custo de publicação | Não foi possível consultar Billing; banda observada em captura anterior excedia a franquia inclusa | Custo zero não comprovado; sem push/deploy |
| Entrada a fechamento | 540 execução segura, 939 lifecycle, 380 storage, mais suites de epoch e auth passaram offline | Forte evidência local sintética; feed, conta, persistência real, fill/stop e reconciliação em produção não exercitados |
| LIVE | Controles permanecem sem alteração; nenhuma ordem enviada | Bloqueado por instrução; exige autorização nova e específica para qualquer ativação/ordem |

Próximo passo externo mínimo: obter captura atual do Billing Central Quant (uso/minutos, cobranças não faturadas e limite). Se não houver cobrança possível e o operador mantiver autorização de custo, preparar uma release explícita incluindo somente alterações revisadas/validadas; antes de deploy, registrar alvo, alteração, impacto, rollback e custo. Após eventual deploy, pedir readback sanitizado do health PAPER e seis controles de modo pelo Shell. Sem essas evidências, não liberar execução PAPER contínua nem LIVE.

Como checagem final desta continuação, Python 3.11.9 executou `pytest` diretamente para `test_falcon_paper_epoch_registry_offline.py`, `test_falcon_paper_epoch_sizing_offline.py` e `test_falcon_paper_epoch_staging_offline.py`: **80 passed em 1,91 s**. Fixtures permanecem locais; nenhum epoch foi ativado ou criado em `/data`.

### Correção local de isolamento para rejeições PAPER — continuação 2026-12-08

Na revisão do candidato dirty confirmei que `PAPER_BLOCKED` e `PAPER_INVALID_PLAN` eram registrados em `PAPER_LOG_FILE` legado antes do roteamento normal por epoch. Corrigi o diagnóstico para Falcon com epoch selecionada: usar somente o log da epoch após validar seu contexto; se o manifesto/contexto estiver inválido, ou a rejeição não tiver dono identificável enquanto houver seleção de epoch, não gravar no log legado. O resultado de execução continua bloqueado; não há fallback para posição/seen/log compartilhados nessas rejeições. Os demais bots e Falcon sem epoch mantêm o caminho anterior.

Regressões adicionadas ao teste existente: execução PAPER desabilitada, plano inválido e manifesto de epoch inválido, verificando que o log legado não é criado e que, com epoch válida, o evento vai ao log isolado. Validações executadas no Python 3.14 pelo runner que bloqueia rede, DNS, HTTP, subprocessos e `.env`, com dados temporários: `--paper-executor-idempotency` **70 passed, 17 subtests em 3,00 s**; `--falcon-paper-epoch` **71 passed em 1,97 s**; `--paper-integrated-disk-guard-no-flask` **382 passed, 13 skipped, 1 deselected e 17 subtests em 366,93 s**. `git -c core.whitespace=cr-at-eol diff --check` passou nos dois arquivos de código alterados nesta correção.

As alterações só existem no candidato local, que permanece dirty; nenhum commit, push, deploy, escrita em Render/Upstash/`/data`, mudança de modo ou ordem ocorreu. A autenticação e o estado operacional PAPER atuais, custo de publicação e integração live continuam sem readback recente. A sugestão de 10 USDT continua exclusivamente notional PAPER isolado e não é risco máximo nem capital LIVE. Este ajuste melhora isolamento local, mas não libera a epoch: faltam inventário/integração Redis completa, state/latch íntegros e readiness operacional recente.

### Inventário Redis PAPER Falcon revisado — continuação 2026-12-08

Completei a revisão estática dos acessos a `redis_get_json`, `redis_set_json`, `redis_list_append` e wrappers REST de eventos em `bots/falcon.py`. As 11 famílias de estado PAPER têm mapeamento explícito para `falcon:paper_epochs:<epoch>:...`: positions, signals, trades, events, funnel, last scanned candles, cooldowns, daily/monthly summary sent, management alert guard e central-only reconciliation tombstones. A configuração ativa troca os nomes usados pelas chamadas ordinárias; com autoridade inválida, os wrappers bloqueiam leitura/escrita das chaves PAPER legadas. A leitura legada de events só preserva registros explicitamente não-PAPER; o stream PAPER da epoch é lido/escrito separadamente. Posições/seen/lifecycle/outcome e seus logs são roteados pelo ledger em `/data` da epoch; Registry tem módulo e arquivo próprios carregados read-only durante a validação e mutações limitadas ao namespace daquele Registry.

As chaves de proteção de conta/ordens e incidentes LIVE (reserva de client-order-id, lock global de entrada após falha de stop, terminal acknowledgement/recovery e locks de lifecycle de emergência) permanecem globais intencionalmente; não são history PAPER nem autoridade do ledger PAPER. Essa separação é necessária para um interlock LIVE continuar único caso mais de um componente o consulte. Não encontrei outro uso de Redis no scanner/manager PAPER além das famílias listadas, mas isso é inspeção do código local e não inventário do conteúdo remoto Upstash. Os testes `--falcon-paper-epoch-integration` passaram com **2 passed, 172 deselected**; `--falcon-paper-epoch-staging`, **9 passed**; e `--falcon-management-safety`, **174 passed**. Todos foram executados pelo runner com bloqueio de rede e dados temporários.

Isso corrige a pendência anterior de implementação e teste local do namespace Redis da epoch, não a prontidão operacional: o ambiente de produção ainda não tem epoch configurada/ativa conforme evidência disponível, não houve leitura atual de health/latch, e não foi validado um ciclo no Render/Upstash. O staging continua deliberadamente em preparação local; não ativar automaticamente nem copiar o conteúdo histórico. Billing/custo também permanece não confirmado. Sem alterações adicionais de código nesta revisão, nenhum dado remoto foi lido/escrito, e o worktree/HEAD permanecem os mesmos.

### Super History e confirmação do sizing — continuação 2026-12-08

Confirmei o contrato do histórico da epoch: `record_event()` encaminha eventos PAPER ao stream Redis namespaced; `get_events()` agrega esse stream ao endpoint Falcon `/events`, mas filtra PAPER da chave global legada. `falcon_log_super_history()` deliberadamente não escreve no Super History compartilhado quando a epoch está configurada, evitando misturar a nova simulação com o histórico global. Portanto, a ausência na tela/arquivo global de Super History é uma limitação de projeção e relatório, não evidência de perda do ledger PAPER: posições, lifecycle e outcomes continuam no ledger/logs isolados. Falha do stream Redis segue visível pela telemetria de persistência e precisa ser avaliada no readback operacional; esta análise de código não verifica Upstash.

O valor aprovado para esta preparação local permanece **10 USDT de notional simulado por entrada**, exclusivamente via default/variável dedicada PAPER, sem leitura de sizing LIVE. O runner offline agora oferece `--falcon-events-redis` para reproduzir a regressão de roteamento: **14 passed em 1,81 s**; `--falcon-paper-epoch`: **71 passed em 3,01 s**. O runner bloqueia rede, subprocessos e leitura de `.env`; os testes usam fakes/fixtures. O seletor foi adicionado ao runner já modificado, sem descartar mudanças preexistentes. Nenhum epoch real foi criado/ativado, e não houve escrita em Render, Upstash ou `/data`.

### Revalidação do gate HTTP e configuração Render — continuação 2026-12-08

Confirmei em checkout que `central_wsgi.py` serve `main.app`; os `Flask()` individuais nos módulos de bots não são o WSGI de produção. `main.py` registra autenticação global antes das rotas, com exceção somente para `GET /healthz` sem query e sem falha de origem; o gate global de mutações e o de runtime vêm antes das rotas também. A suíte completa `--personal-http-auth`, sob o runner que bloqueia rede, subprocessos e `.env`, passou: **253 testes em 131,02 s**.

Em inspeção Render somente leitura, o serviço `central-robos-bingx` está em uma instância Standard, com disco `/data` de 4 GB, auto-deploy Off, comando `GUNICORN_CMD_ARGS='' gunicorn -c gunicorn.conf.py central_wsgi:app`, allowlist pública `0.0.0.0/0` e health path `/healthz`. O deploy Live é `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, igual ao HEAD verificado; o worktree, porém, continua dirty e suas mudanças não estão nesse deploy. A lista de nomes contém as duas variáveis de auth HTTP, sem que valores tenham sido lidos. A consulta lista variáveis diretas e não cobre grupos vinculados; tampouco prova os valores de trading nem configuração de epoch.

GETs públicos sem credenciais retornaram `/livestatus` **401** e `/healthz` **200**, compatíveis com o gate e a exceção mínima de liveness. Isso é evidência atual de proteção HTTP básica, não auditoria de cada fluxo de negócio, teste autenticado atual ou prontidão de trading. Billing/pipeline minutes não foram consultáveis pelas ferramentas disponíveis, então custo zero de deploy não está comprovado e nenhuma publicação/configuração foi alterada. A tentativa de feedback ao Render não foi aceita por limite de envios; não houve nova tentativa.

Na mesma revisão corrente, reexecutei `--paper-integrated-disk-guard-no-flask`: **382 passed, 13 skipped, 1 deselected e 17 subtests em 418,89 s**; `--falcon-paper-epoch-integration`: **2 passed, 172 deselected em 1,91 s**; e `--falcon-management-safety`: **174 passed em 125,98 s**. Os três usam o runner offline com estado temporário; não validam conectividade ou estado de produção. Removi uma condição `--personal-http-auth` duplicada introduzida no runner ao conectá-lo; o seletor original agora executa o conjunto completo, e não houve mudança de código de aplicação nesta auditoria HTTP.

### Leitura de telemetria do serviço — continuação 2026-12-08

Confirmei o workspace e serviço pelo Render MCP; consulta somente leitura. No intervalo 22:15–23:15 UTC, `/healthz` recebeu as chamadas periódicas esperadas com HTTP 200; `/livestatus` teve um GET sem autenticação com HTTP 401; houve um POST para `/can_open_trade` com HTTP 200 e latência de 7,3 s. Não houve registros de request 5xx nesse intervalo. Métricas mostraram uma instância, CPU entre 0,26 e 0,53 na unidade `cpu` devolvida pela API (não interpretada como porcentagem) e memória entre aproximadamente 0,73 e 0,95 GB.


Ampliei e paginei o filtro de request logs para as 24 horas encerradas em 2026-12-08 23:46 UTC: **158** registros de `POST /can_open_trade`, todos status 200 e `python-requests/2.34.2`, vindos de um único endereço de origem. Os horários estão distribuídos por vários grupos ao longo do dia. O MCP não identifica o componente proprietário; o endereço foi mantido fora deste relatório. Portanto, não é uma chamada isolada, mas ainda não é possível atribuí-la ao usuário ou a um bot conhecido. Não interpretar HTTP 200 como decisão ALLOW ou ordem preenchida.

Busca somente-leitura neste checkout encontrou chamadas ao endpoint em sete módulos de bots, mas isso é apenas inventário de clientes possíveis, não autoria dos requests observados. No Windows local, a consulta sanitizada a processos Python não encontrou command lines contendo nomes Falcon/Central ou a rota; esse filtro não descarta processos cuja URL venha de ambiente/configuração nem clientes remotos. Tentativa somente-leitura de listar o workspace Mini Central para verificar eventual cliente remoto retornou exigência de reautenticação; não foi repetida. A origem dos 158 requests permanece não atribuída.

Refinei a hipótese com telemetria do próprio Central: logs de startup de 2026-12-08 00:15 UTC registram `enabled=true` e workers iniciados para os sete bots. Em quatro clientes (`COBRA`, `DONKEY`, `TRENDPRO`, `MEME`), o código usa `RENDER_EXTERNAL_URL` como fallback para o Risk Manager; outros módulos também podem usar URL Central configurada. A ferramenta Render de nomes de env vars não mostra override direto `CENTRAL_BASE_URL`, `CENTRAL_QUANT_URL`, `CENTRAL_URL` ou `CENTRAL_CAN_OPEN_TRADE_URL`, mas omite env groups e não lista variáveis de plataforma como prova de valor. Assim, autochamadas do próprio serviço são uma hipótese plausível para o IP único/`python-requests`, não uma atribuição comprovada nem garantia de que todos os requests sejam internos. O serviço consultado segue com 1 instância; nada foi alterado.

Reauditoria C3 no checkout local atual (`codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, com alterações preexistentes preservadas): `--registry-writers` **102 passed em 261,68 s**; `--c3-dormant-startup` **24 passed e 3 subtests passed em 478,42 s**; `--registry-lock-audit` **1 passed, 101 deselected em 91,06 s**. Os testes foram executados pelo runner offline; `main.py` local está modificado apenas no roteamento/exclusão Falcon da epoch e não ativa C3. Isso confirma a cobertura local dos 19 callsites/lock local e startup default-off selecionados, mas não prova ausência de writers externos nem altera o limite: o desenho observado de serviço único favorece o `RLock` local; C3 permanece preservado e dormente. Nenhuma alteração de aplicação, configuração, deploy, controle de trading ou ordem ocorreu nesta reauditoria.

Revalidação externa somente-leitura em 2026-12-09 00:11 UTC: o deploy mais recente permanece `live` no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, concluído em 2026-12-08 00:15:22 UTC; há uma instância. Request logs entre 2026-12-08 22:11 UTC e 2026-12-09 00:11 UTC mostram **6** `POST /can_open_trade`, todos HTTP 200, `python-requests/2.34.2`, um endereço de origem. A atribuição continua indeterminada; autochamadas dos bots próprios são plausíveis dado o código e startup anterior, mas payload/decisão não estão nos request logs. Não houve leitura de secrets/valores de ambiente, chamada autenticada ao app, alteração externa ou custo de deploy.

Buscas somente-leitura em application logs para `ENABLE_REAL_TRADING`, `BROKER_DRY_RUN`, `FALCON_MODE`, `CENTRAL_REAL_EXECUTION_ENABLED` e `CENTRAL_PAPER_EXECUTION_ENABLED` não retornaram registros no período desde o deploy atual até 2026-12-09 00:11 UTC. Isso não indica valor true/false; apenas confirma que os logs não suprem o readback. A integração Render desta sessão não oferece Shell, e o health PAPER autenticado continua sem confirmação atual. Próxima ação necessária do operador: executar no Shell o one-liner sanitizado do relatório de prontidão e compartilhar somente os campos de health/modos, sem credenciais.

Auditoria do SHA exato Live `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`: o hook de Basic auth executa globalmente antes de `/can_open_trade`; o handler retorna a decisão de risco HTTP 200 também para DENY. O wrapper pode chamar o Auto Real Execution Bridge somente com controles de execução LIVE armados, mas os valores atuais não foram consultados. A política de execução personalizada exige um contrato Falcon explícito de caminho único; se estiver ausente, o bridge retorna `executed=false` fail-closed. A busca de app logs por `CAN_OPEN_TRADE`/`AUTO_REAL` na janela 22:40–22:50 UTC não encontrou eventos; isso não revela o payload nem prova ausência de ordem no cliente após receber ALLOW.

No arquivo temporário arquivado exatamente de HEAD/Live, com runner que bloqueia sockets/DNS/HTTP/subprocessos e redireciona estado para diretório temporário, `--personal-http-auth` passou com **253 testes em 128,83 s** e `--personal-execution-safety` passou com **524 testes em 1.035,35 s**, usando a venv offline preexistente com `ccxt 4.5.88`. A primeira tentativa do segundo seletor no Python de sistema falhou apenas na coleta por falta de `ccxt`; não instalou pacote e foi repetida com a venv já existente. As suítes não chamaram produção/exchange e não comprovam os controles atuais do Render ou a natureza desses requests. Não bloqueei a rota, não alterei controles, configuração, dados, serviço ou deploy.

Revalidação adicional desta continuação: `py -3.14 -m pytest -q tests/test_falcon_paper_epoch_sizing_offline.py tests/test_falcon_paper_epoch_registry_offline.py tests/test_falcon_paper_epoch_staging_offline.py` — **80 passed em 3,40 s**; `git -c core.whitespace=cr-at-eol diff --check` passou. O sizing aprovado para esta preparação continua em **10 USDT de notional simulado por entrada**, dedicado exclusivamente à epoch PAPER; não representa margem ou risco LIVE, não lê variáveis de sizing LIVE e não envia ordens. Os testes usam fixtures locais e não criam nem ativam uma epoch real. Nenhuma mudança de código foi feita nesta revalidação.

### Revalidação dos gates de execução offline — continuação 2026-12-09

Checkout reconfirmado em `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; alterações rastreadas e não rastreadas preexistentes foram preservadas. No runner isolado que bloqueia rede, `--falcon-paper-epoch` passou com **71 testes em 2,34 s** e `--falcon-paper-epoch-staging` com **9 em 0,77 s**. Na venv offline já existente (`ccxt 4.5.88`), `--entry-fill-stop` passou com **39 em 2,55 s** e `--personal-execution-safety` com **540 em 1.076,99 s (17m56s)**. Os testes são fakes/fixtures offline; não são prova de fill, posição ou stop numa conta real/Demo. `git -c core.whitespace=cr-at-eol diff --check` passou e nenhum arquivo de aplicação foi editado nesta etapa.

### Atualização Render somente-leitura — 2026-12-09

O deploy Live segue no commit `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; os módulos de epoch PAPER são arquivos não rastreados no checkout local e não existem no tree desse commit, portanto ainda não compõem o release em execução. A listagem de variáveis retornou apenas nomes configurados diretamente no serviço: não mostrou `CENTRAL_FALCON_PAPER_EPOCH_ID`, `CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT` nem `FALCON_PAPER_NOTIONAL_USDT`; env groups são omitidos pela ferramenta, logo a ausência de grupos não está provada. Nenhum valor de variável ou secret foi lido. Consultas recentes ao Loki para os marcadores de health/epoch responderam HTTP 503 (`log retrieval is currently unavailable`); feedback técnico sanitizado foi enviado ao Render. Billing não foi consultável e nenhum deploy, reinício, mudança de ambiente ou escrita em `/data`/Upstash foi feito. O health autenticado atual, os controles de modo atuais e estado de posições/ordens continuam pendentes de leitura manual no Shell/conta.

Revalidação do executor PAPER integrado: `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --paper-integrated-disk-guard-no-flask` — **382 passed, 13 skipped, 1 deselected e 17 subtests em 382,45 s**; `--falcon-paper-epoch-integration` — **2 passed, 172 deselected em 1,45 s**. O runner bloqueou rede e usou dados temporários. `git diff --check` passou; o status do checkout contém as mesmas alterações locais preexistentes e apenas este relatório recebeu acréscimos. Nada foi publicado ou ativado.

Tentativa adicional de conferir a página de Billing pelo navegador foi interrompida antes de selecionar/operar qualquer janela: o helper `@oai/sky` falhou duas vezes na inicialização, inclusive após reset da sessão, com `failed to write kernel assets: The system cannot find the path specified`. A busca no conector também confirmou que não há ferramenta Render de Billing/usage disponível. Nenhum conteúdo financeiro atual foi obtido; custo zero para publicação segue não comprovado, portanto nenhum build/deploy foi iniciado.

Reconfirmação somente-leitura do estado remoto em 2026-12-09: o deploy Live permanece no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, concluído em 2026-12-08 00:15:22 UTC. Em métricas entre 22:52 e 00:52 UTC, o serviço manteve 1 instância; 13 amostras mostraram CPU de 0,176–0,506 vCPU e memória de 777–949 MB. A consulta de banda apresentou apenas dois buckets horários (179,93 MB e 0,066 MB), não uma reconciliação de consumo mensal/cobrança. Nada nesta leitura comprova health PAPER ou os modos atuais. Nenhuma configuração ou serviço foi alterado.

Smoke test HTTP público em 2026-12-09 00:53 UTC, sem credenciais e descartando os corpos: `GET /healthz` **200**, `GET /livestatus` **401** e `GET /paper_integrated/health` **401**. Isso confirma liveness e rejeição anônima nas duas rotas privadas; não comprova autenticação válida, conteúdo do health, modos, persistência ou prontidão PAPER. A chamada não alterou estado do serviço.

Inspeção local do próprio SHA publicado confirmou a explicação: em `main.py`, o hook global de Basic auth só isenta `GET /healthz` sem query, após as verificações de origem; `/livestatus` e `/paper_integrated/health` não recebem essa exceção. O handler de liveness retorna apenas `ok/status` (ou 503 em draining/indisponibilidade) e explicitamente não representa prontidão de trading. A resposta HTTP do endpoint não foi lida nesta inspeção; a evidência combina códigos HTTP com código-fonte exato de `1ecfa8a`.

Reexecução no checkout atual: `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-http-auth` — **253 passed em 106,42 s**. O runner isola dados e bloqueia rede e leitura de `.env`; isso valida cenários locais/sintéticos de autenticação, não credenciais válidas nem estado atual do serviço.

### Revalidação isolada da epoch — continuação 2026-12-09

No checkout atual e com os arquivos de trabalho preexistentes preservados, repetidos os testes pelo runner offline que bloqueia rede: `--falcon-paper-epoch-integration` — **2 passed, 172 deselected em 1,43 s**; `--falcon-paper-epoch` — **71 passed em 1,96 s**; `--falcon-paper-epoch-staging` — **9 passed em 0,58 s**. Além disso, pytest direto dos módulos offline de sizing, registry e staging passou **80 testes em 2,58 s**. As rotinas de staging só escreveram sob diretórios temporários dos testes; nenhuma epoch foi criada em `/data`, ativada ou publicada. Os resultados validam contratos locais/sintéticos, não autenticação da conta, execução real PAPER, saúde do Render nem prontidão LIVE.

Revalidação do caminho de fill/stop dependente de broker, usando o venv offline preexistente `..\.offline-envs\cq-ccxt-4.5.88` (sem instalar pacotes): `python.exe -I tests/run_falcon_pilot_minimal_offline.py --entry-fill-stop` — **39 passed em 2,89 s**. A tentativa inicial com o Python 3.14 de sistema não coletou os dois módulos por ausência de `ccxt`; foi interrompida na coleta e substituída pela execução no venv preexistente. O runner bloqueia rede e utiliza fakes/fixtures: isso não comprova fill ou stop na conta Demo/produção.

Nova consulta somente-leitura ao histórico de deploys Render às 2026-12-09 01:01 UTC confirma que o deploy Live continua no commit `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, ID `dep-dcbkmv59fdbs73btf8cg`, concluído em 2026-12-08 00:15:22 UTC. Nenhum deploy novo, alteração de configuração ou escrita no serviço ocorreu.

Para cobrir o ciclo PAPER mais amplo, executei o módulo inteiro com o runner offline e o venv preexistente `..\.offline-envs\cq-ccxt-4.5.88`: `python.exe -I tests/run_falcon_pilot_minimal_offline.py --paper-executor-idempotency` — **70 passed e 17 subtests em 3,14 s**. A seleção inclui entry/ledger/lifecycle/outcome isolados, idempotência e concorrência em fixtures temporárias. É prova de regressão sintética no checkout, não um fill, posição, stop ou fechamento observado em conta Demo/produção.

Smoke test público atual em 2026-12-09: `GET /healthz` **200**, `GET /livestatus` anônimo **401**, `GET /paper_integrated/health` anônimo **401**. Os corpos foram descartados e nenhuma credencial foi usada. Isso confirma liveness e autenticação negativa, mas não prova health autenticado, modos, estado do disco ou prontidão PAPER.

### Regressão de gestão e autenticação — continuação 2026-12-09

No checkout atual, com o runner offline e sem acesso à aplicação/corretora: `..\.offline-envs\cq-ccxt-4.5.88\Scripts\python.exe -I tests/run_falcon_pilot_minimal_offline.py --falcon-management-safety` — **174 passed em 104,05 s**; `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --personal-http-auth` — **253 passed em 109,27 s**. Isso cobre cenários sintéticos de gestão/stop/reconciliação e política de autenticação; não é prova de conta Demo nem de modo atual do Render.

### Auditoria C3 no checkout atual — continuação 2026-12-09

`py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --registry-writers` — **102 passed em 260,36 s**; `--c3-dormant-startup` — **24 passed e 3 subtests em 491,45 s**; `--registry-lock-audit` — **1 passed, 101 deselected em 94,44 s**. Os resultados cobrem o inventário estático dos writers selecionados, o lock local e o comportamento default-off de startup no código atual. Com o serviço Render observado em uma instância, isso sustenta manter C3 distribuído fora do caminho crítico para o cenário de uma conta/operador; não exclui writers externos não observáveis por estes testes e não prova configuração atual de production. Nenhum signer foi criado nem C3 ativado.

Tentativa de leitura somente visual do Billing foi encerrada porque a ferramenta Computer Use não inicializou (`failed to write kernel assets: The system cannot find the path specified`). Não cliquei nem alterei a UI. A franquia/custo atual de build segue sem confirmação; não foi iniciado deploy.

Revalidação da persistência do executor PAPER atual: `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --paper-integrated-disk-guard-no-flask` — **382 passed, 13 skipped, 1 deselected e 17 subtests em 367,47 s**. Runner offline, estado temporário e sem Flask externo; isso fortalece as verificações locais de disco/mount, mas não prova o `/data` de produção nem libera admissão PAPER.

### Continuação da auditoria local e Render — 2026-12-09

Reabri o checkout antes de prosseguir: branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; mantidas todas as alterações e arquivos não rastreados. A skill Render confirmou que o MCP não tinha workspace selecionado; usei o ID `tea-d8gnnuojo6nc73ep3lg0` do workspace Central Quant, retornado pela listagem atual. Consulta somente-leitura identificou apenas o web service `central-robos-bingx`; o deploy mais recente segue Live no mesmo SHA do HEAD (`dep-dcbkmv59fdbs73btf8cg`, finalizado em 2026-12-08 00:15:22 UTC). As métricas atuais às 01:43 UTC mostram uma instância; CPU 0,24–0,51 unidade e memória 797–949 MB nas amostras retornadas. Isso não demonstra readiness PAPER nem configurações/modes de trading atuais. Não fiz request direto ao serviço nesta rodada.

Correção da preparação local de epoch: as chaves globais de deduplicação `falcon:daily_summary_sent:*` e `falcon:monthly_summary_sent:*` não são mais colocadas no mapa namespaced da epoch, preservando a proteção contra reenvio entre epochs. Dados de resumo permanecem limitados à epoch válida; autoridade inválida retorna antes de leitura/envio. Validação desta alteração: `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --falcon-management-safety` — **179 passed em 112,86 s**; `--falcon-events-redis` — **14 passed em 1,36 s**; `py_compile` e `git -c core.whitespace=cr-at-eol diff --check` passaram. O primeiro ciclo da suíte de gestão encontrou apenas fixture sem `MONTHLY_SUMMARY_MINUTE`, corrigida e validada na repetição. Testes usaram o runner offline; não houve conexão com Redis, alteração em estado persistente ou deploy.

O deploy atualmente Live contém o SHA comprometido, mas não as modificações locais desta preparação. Billing/custo atual e estado autenticado do health PAPER permanecem não verificados; portanto nenhum build, deploy, mudança de configuração, seleção/ativação de epoch ou ação de trading foi executada. C3 continua dormente.

Inventário adicional de nomes no serviço via Render MCP (sem ler valores): `CENTRAL_FALCON_PAPER_EPOCH_ID` e `CENTRAL_FALCON_PAPER_EPOCH_SOURCE_COMMIT` não aparecem na lista direta do serviço. O próprio conector informa que não inclui variáveis de grupos vinculados, portanto não uso isso como prova conclusiva de ausência de seleção por grupo. Também não interpreto a presença de variáveis de segredo ou de controles LIVE como seus valores/estado atual; nenhum segredo foi solicitado ou lido.

Uma reexecução de confirmação encontrou três expectativas antigas na suíte do Registry que ainda mandavam namespaciar os marcadores globais de deduplicação Telegram. Atualizei o contrato offline: a epoch precisa rejeitar `falcon:daily_summary_sent` e `falcon:monthly_summary_sent` como chaves isoláveis, e o runtime map não pode incluí-las. As suítes após a correção passaram: `--falcon-paper-epoch` **71 passed**, `--falcon-paper-epoch-staging` **9 passed**, `--falcon-paper-epoch-integration` **2 passed, 177 deselected**. A falha inicial foi de especificação/testes desatualizados; a correção foi só local, offline, sem Redis/Render.
