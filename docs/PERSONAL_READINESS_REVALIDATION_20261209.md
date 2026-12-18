# Revalidação de prontidão pessoal — 2026-12-09

## Resultado

Sem alterações de aplicação, configuração Render, `/data`, Redis/Upstash ou modo de trading nesta revalidação. Nenhuma epoch foi criada ou ativada em produção. O trabalho local continua separado do deploy Live; PAPER operacional e LIVE não estão certificados.

## Checkout local

- Branch: `codex/personal-falcon-safe-release-20261203`.
- HEAD: `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`.
- O status já continha modificações rastreadas e arquivos não rastreados da preparação local. Foram preservados; nenhuma edição de aplicação foi feita nesta revalidação.
- `git -c core.whitespace=cr-at-eol diff --check` passou.

## Testes locais offline

Reexecutados no checkout atual:

| Comando | Resultado |
|---|---:|
| `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch` | 71 passed |
| `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch-staging` | 9 passed |
| `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch-integration` | 2 passed, 177 deselected |
| `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --paper-executor-idempotency` | 70 passed, 17 subtests passed |

Esses testes exercitam fixtures e estado temporário, não comprovam estado persistido do Render, feed contínuo, conta Demo, execução de ordens nem prontidão LIVE.

### Reexecução Linux/WSL

Para cobrir o ambiente Linux usado pelo serviço, repeti os mesmos seletores no WSL Ubuntu local (Python 3.14.4, pytest 9.0.2), mantendo o runner offline:

| Comando | Resultado |
|---|---:|
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch` | 71 passed |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch-staging` | 9 passed |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --falcon-paper-epoch-integration` | 2 passed, 177 deselected |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --paper-integrated-disk-guard-no-flask` | 400 passed, 17 subtests passed, 1 deselected |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --registry-sync` | 45 passed |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --falcon-signal-identity` | 24 passed |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --personal-position-read-fail-closed` | 44 passed, 1 skipped |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --falcon-events-redis` | 14 passed |
| `python3 -I tests/run_falcon_pilot_minimal_offline.py --trading-mode-defaults` | 9 passed |

Essa cobertura aumenta a confiança nos guards POSIX e nos contratos de storage em fixtures; continua sem acessar `/data` do Render, Redis/Upstash ou exchange.

A tentativa Linux `--personal-http-auth` parou na coleta porque Flask não está instalado no Python do WSL (`ModuleNotFoundError: flask`). Não instalei pacote nem habilitei rede; a suíte de autenticação passou anteriormente no Python Windows, mas esta rodada não constitui uma validação Linux dessa suíte.

## Render — leitura somente

- Workspace: Central Quant (`tea-d8gnnuojo6nc73ep3lg0`); serviço: `central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`).
- Deploy Live consultado: `dep-dcbkmv59fdbs73btf8cg`, SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, igual ao HEAD comprometido.
- Auto-deploy Off; uma instância; disco persistente `/data` de 4 GB; plano Standard; health check `/healthz`.
- Os módulos locais de nova epoch são não rastreados e não fazem parte desse deploy.
- Smoke test sem credenciais, corpos descartados: `/healthz=200`, `/livestatus=401`, `/paper_integrated/health=401`. Isso confirma liveness e rejeição anônima, não o conteúdo autenticado do health PAPER.
- Smoke test repetido nesta continuação produziu os mesmos três códigos: `200`, `401`, `401`, sem ler corpos nem usar credenciais.
- Métricas entre 19:33Z e 20:33Z: uma instância; CPU de 0,16 a 0,50 vCPU; memória de aproximadamente 0,81 a 0,96 GB. Houve apenas uma amostra de latência HTTP (`200`, cerca de 4 ms); amostra insuficiente para concluir p95 ou estabilidade.
- A consulta atual de logs de erro falhou com HTTP 503 (`log retrieval is currently unavailable`). Feedback foi enviado ao Render. Nenhum log de aplicação foi interpretado como ausência de erros.
- Billing/uso de pipeline não está disponível por esta integração. Custo zero de build/deploy não foi confirmado.
- Nova consulta read-only nesta continuação confirmou o mesmo workspace, serviço, configuração e deploy Live/HEAD; nenhum deploy novo apareceu. O Render CLI não está instalado localmente e a integração não expõe Shell. Nenhuma ferramenta de terminal foi instalada nem usada para contornar isso; o health PAPER e os valores dos controles continuam dependendo de leitura sanitizada pelo operador no Shell do serviço.

## Gates ainda abertos

1. Ler no Shell do serviço o health PAPER atual e os controles de modo sem imprimir credenciais; a saída autenticada mais recente compartilhada anteriormente é antiga e indicava `PAPER_STATE_FILES_MISSING` e reconciliação necessária.
2. Manter o latch e o histórico legado intactos e em quarentena; não criar ledgers vazios para converter estado desconhecido em estado flat.
3. Antes de qualquer publicação, confirmar Billing/limite de gasto e aceitar explicitamente a interrupção: o serviço tem disco persistente, o que desativa deploys sem interrupção segundo a [documentação de deploys do Render](https://render.com/docs/deploys.md).
4. A epoch local continua inativa e não publicada; só pode avançar após revisar e versionar o artefato, provar isolamento no release e realizar validação operacional PAPER controlada.
5. LIVE permanece fora do escopo de execução desta etapa. Não alterar `ENABLE_REAL_TRADING`, `BROKER_DRY_RUN`, `FALCON_MODE` nem enviar ordens reais.

## Limites da evidência

O status `Live` e os códigos HTTP públicos não provam admissão PAPER, ledger persistido, valores atuais dos controles ou execução em conta. A listagem de variáveis revela nomes, não valores; variáveis de grupos podem não aparecer. Nenhum segredo foi lido. Não houve commit, push, build, deploy, reinício, escrita persistente ou ordem.

## Auditoria requisito → evidência

| Requisito do objetivo | Evidência atual | Situação |
|---|---|---|
| Preservar trabalho local e validar sem rede | Branch/HEAD conferidos; alterações rastreadas e não rastreadas preservadas; `diff --check` limpo; suites offline registradas neste relatório | Validado para esta rodada local |
| Demonstrar necessidade de C3 antes de promovê-lo | A auditoria anterior deste mesmo checkout registrou 102 testes de writers, 24 testes + 3 subtests de startup default-off e 1 teste/101 deselected de lock; Render tinha uma instância | C3 distribuído não demonstrado necessário para o cenário observado; manter dormente. Writers externos/manuais não estão excluídos |
| Preservar/quarentenar histórico Falcon sem inventar reconciliação | Leituras operacionais compartilhadas anteriormente indicaram latch válido com reconciliação requerida e `PAPER_STATE_FILES_MISSING`; não houve escrita em `/data`/Redis nesta rodada | Quarentena é a decisão segura; estado remoto atual ainda precisa de readback autenticado recente |
| Isolar uma nova epoch PAPER | Testes offline da epoch: 71; staging: 9; integração: 2 (177 deselected). Módulos permanecem locais/não rastreados e não estão no SHA publicado | Preparação local validada nos seletores executados; não publicada nem ativada; isolamento de produção não comprovado |
| Confirmar health, controles e estado persistido atuais em produção | `/healthz=200`; rotas privadas anônimas `401`; não houve leitura autenticada do corpo do health nesta rodada; saída Shell autenticada previamente compartilhada está desatualizada | Não verificado. Não inferir prontidão PAPER nem valores atuais dos modos |
| Validar operação PAPER de ponta a ponta em conta/serviço | Fixtures offline passaram, mas não há evidência recente de conta Demo, feed, fill simulado, posição, stop, fechamento e reconciliação ativa no Render | Pendente |
| Publicar com custo conhecido e rollback | Billing atual não disponível pela integração; custo zero não comprovado; deploys com disco persistente podem interromper a instância | Não publicar nem reiniciar até confirmar custo, janela, alvo e rollback |
| Manter LIVE desativado e ordens reais fora do escopo | Nenhum controle foi alterado e nenhuma ordem foi enviada nesta rodada; valores atuais dos controles não foram lidos | Ações do agente respeitaram o limite; readback atual dos valores continua pendente |

### Progresso e bloqueios

Para evitar uma porcentagem enganosa, considero “progresso desta etapa de prontidão” como seis gates de mesmo peso: (1) validação local/reprodutível, (2) auditoria C3, (3) isolamento de epoch local, (4) health/modos/estado persistido atual em produção, (5) exercício PAPER operacional e (6) release com custo/rollback confirmados. Os três primeiros têm evidência local suficiente para esta etapa; os três últimos seguem incompletos. Estimativa de progresso documental/técnico desta etapa: **50% (3 de 6 gates)**; isso não é uma estimativa de que o projeto inteiro esteja 50% construído, nem significa que esteja pronto para operação.

Não há inventário versionado de todo o escopo do produto que permita calcular honestamente um percentual do projeto inteiro. Portanto esse percentual permanece **não estimável com a evidência disponível**; não vou substituir a falta de baseline por um número inventado.

Próximas evidências necessárias: readback recente no Shell do health PAPER e dos controles, sem credenciais; confirmação de estado de posições/ordens na conta Demo; revisão e publicação explícita da epoch somente após confirmar Billing/custo e aceitar a janela de interrupção; depois, validação PAPER controlada e relatório de divergências. Até então, PAPER não está certificado e LIVE segue proibido por este objetivo.

### Revalidação Render somente-leitura — 2026-12-09 21:00 UTC

Confirmei novamente o workspace Central Quant (`tea-d8gnnuojo6nc73ep3lg0`) e o único serviço listado nele: `central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`). A configuração segue com Auto-Deploy desligado, uma instância, plano Standard, disco `/data` de 4 GB e health check `/healthz`. O deploy mais recente continua `live`, ID `dep-dcbkmv59fdbs73btf8cg`, no SHA comprometido `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; não inclui os arquivos locais não rastreados da epoch.

Nova chamada HTTP pública, sem credenciais e sem ler/imprimir corpos: `/healthz=200`, `/livestatus=401` e `/paper_integrated/health=401`. Isso confirma somente liveness e rejeição anônima, não o conteúdo autenticado do health nem os controles PAPER/LIVE.

Métricas da última hora: uma instância; CPU aproximadamente 0,086–0,660 vCPU e memória aproximadamente 749–966 MB. A métrica de latência p95 forneceu somente dois pontos (2,14 ms e 4,06 ms), insuficientes para caracterizar p95 ou estabilidade. A consulta de logs de erro retornou cinco respostas HTTP 502 entre 2026-12-05 e 2026-12-08, algumas próximas a horários de deploy; os registros são request logs, não explicam a causa e não foram correlacionados a uma falha da aplicação. Não inferi causa nem ausência de erro operacional.

Sem leitura de secrets/valores de ambiente, chamada autenticada, mudança de configuração, deploy, reinício, escrita em `/data`/Redis ou ordem. Billing atual e custo de publicação seguem sem confirmação.

### Reexecução local e Billing — 2026-12-09 21:03 UTC

No checkout reconfirmado, com o runner offline: `--falcon-paper-epoch` **71 passed**; `--falcon-paper-epoch-staging` **9 passed**; `--falcon-paper-epoch-integration` **2 passed, 177 deselected**. As fixtures não acessam produção nem ativam epoch.

Tentei uma leitura visual somente do Billing pelo helper Computer Use; sua inicialização falhou com `failed to write kernel assets: The system cannot find the path specified`. Não tentei usar outro mecanismo de UI nem alterei a página. A franquia, cobranças atuais e custo de publicação continuam sem confirmação. Nenhum arquivo de aplicação foi alterado nesta continuação.

### Suítes adicionais de segurança — 2026-12-09

No mesmo checkout e na venv offline preexistente `cq-ccxt-4.5.88`, o runner isolado/bloqueado para rede executou `--personal-execution-safety`: **545 passed em 1.468,47 s**; e `--entry-fill-stop`: **39 passed em 7,63 s**. A suíte ampla cobriu os cenários sintéticos selecionados de controles e segurança de execução; a outra cobriu os contratos simulados de entrada/fill/stop. Nenhuma conectou à exchange ou ao Render e não comprovam comportamento em conta Demo/produção.

### Revisão estática dos guards da epoch — 2026-12-09

Nos módulos locais `falcon_paper_epoch_registry.py` e `falcon_paper_epoch_staging.py`, confirmei que a resolução de uma epoch configurada exige `FALCON_MODE=PAPER`, `CENTRAL_PAPER_EXECUTION_ENABLED=true`, `BROKER_DRY_RUN=true` e que `ENABLE_REAL_TRADING`, `CENTRAL_REAL_EXECUTION_ENABLED` e `CENTRAL_REAL_PILOT_ENABLED` estejam presentes e explicitamente falsos; valor ausente, inválido ou capability real ligada rejeita a seleção. O staging tem preflight read-only por padrão; `--apply` cria somente uma epoch `PREPARED`, registra SHA-256 do latch legado, grava o manifesto versionado por último e declara que não ativa nem muda a configuração do runtime. A busca de chamadas de ordem/broker nos três módulos da epoch não encontrou API de submissão de ordens. Isso é evidência estática limitada a esses módulos e seus testes; não prova todos os callsites da aplicação, isolamento end-to-end ou comportamento do release em produção. Os módulos seguem locais/não publicados.

### Completude do ciclo PAPER/Lifecycle — 2026-12-09 21:56 UTC

No checkout atual, com a venv offline `cq-ccxt-4.5.88` e o runner bloqueando rede, `--personal-lifecycle-completeness` concluiu com **938 passed, 1 skipped em 1.270,33 s**. O seletor inclui sizing/fill/cancelamento, identidade Falcon, leitura de posições fail-closed, contenção/recuperação de disaster stop, reconciliação central e fechamento manual. O skip permanece contabilizado como skip; nada aqui representa operação real ou em conta Demo. `git -c core.whitespace=cr-at-eol diff --check` passou depois da atualização.

### Evidência operacional e financeira fornecida pelo operador — 2026-12-09

O operador compartilhou uma leitura recente do Render Shell, impressa como `09/12/2026 23:44:13`: `data_mount_verified=true`, porém `PAPER_STATE_FILES_MISSING`, sem arquivos de estado válidos nem contagens; `admission_ready=false`; reconciliação Falcon necessária (`FALCON_PAPER_RECONCILIATION_REQUIRED`). O latch aparece presente, na versão esperada e ainda com `reconciliation_required=true`, motivo categorizado como reconciliação de sinal aceito. Os controles exibidos permanecem PAPER (`FALCON_MODE=paper`, paper execution true, dry-run true) e LIVE desligado (`ENABLE_REAL_TRADING=false`, `CENTRAL_REAL_EXECUTION_ENABLED=false`, `CENTRAL_REAL_PILOT_ENABLED=false`). Trato isso como saída fornecida pelo operador, não como uma nova leitura minha no Render.

Nas capturas de Billing do operador: **2/1.000 minutos de pipeline** incluídos e linha de cobrança de pipeline em **US$ 0,00**; Starter selecionado, com 1.000 minutos incluídos e limite de gasto mensal de pipeline em US$ 5. Na mesma captura, os encargos totais do workspace eram **US$ 17,04 no mês até então**, com **US$ 53,25 projetados para dezembro** (Serviços US$ 7,54; Banda US$ 2,25; assinatura do workspace US$ 7,25). Assim, as imagens sugerem que minutos de build não são o bloqueio financeiro imediato, mas **não** significam custo total zero: um deploy/reinício continua sujeito à interrupção do serviço e aos custos correntes de serviços/banda. Os valores são o retrato das capturas, não uma consulta de faturamento em tempo real.

### Limite de promoção da epoch — 2026-12-09

No início desta continuação, o staging só criava `PREPARED` e o loader exigia `ACTIVE`, sem comando de promoção. Foi então adicionada localmente a ferramenta `falcon_paper_epoch_activation.py`: modo padrão somente leitura; modo `--apply` exige confirmação digitada exata do ID e SHA; verifica flags PAPER/LIVE, uma única epoch ativa, arquivos/Registry vazios, latch legado ainda requerido e hash preservado; cria tentativa e recibo versionado; grava `ACTIVE` por escrita atômica como marcador final; falhas deixam artefatos de revisão e não limpam nem revertem automaticamente. O loader agora exige o recibo de ativação correspondente. O comando não foi executado contra `/data` ou qualquer serviço.

A revisão do checkout sujo encontrou rotas candidatas em `bots/falcon.py` para entrada e ciclo do manager via epoch, atrás de gates de contexto ACTIVE e health integrado pronto. O teste de scanner → executor → manager → outcome em fixture existe, mas isso não comprova roteamento operacional completo. O documento de preparação anterior registra lacunas em readers/writers e sincronização genérica; esse registro precisa ser conciliado com as alterações locais atuais e seus testes antes de declarar integração completa. O novo protocolo de promoção é uma implementação local validada sinteticamente, não uma autorização ou ativação em produção. Não publicar nem alterar `/data`/Redis até revisar e versionar o conjunto completo.

### Revalidação offline desta continuação — 2026-12-09

Confirmei novamente branch `codex/personal-falcon-safe-release-20261203`, HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` e checkout com alterações locais rastreadas/não rastreadas; foram preservadas. No mesmo estado, os comandos isolados concluíram: `--falcon-paper-epoch`: **71 passed**; `--falcon-paper-epoch-staging`: **9 passed**; `--paper-executor-idempotency`: **70 passed, 17 subtests passed**; `--paper-integrated-disk-guard-no-flask`: **387 passed, 13 skipped, 1 deselected, 17 subtests passed**. `--falcon-paper-epoch-integration` também foi reexecutado: **2 passed, 177 deselected**. A suíte ampla levou 349,17 s. Esses resultados são reproduzíveis, offline e baseados em estado temporário; não validam fonte de mercado real, `/data` do Render, Redis, conta Demo ou operação contínua.

O teste `test_falcon_epoch_scanner_entry_manager_and_outcome_are_isolated`, incluído na suíte de idempotência, cobre uma iteração sintética do scanner real, entrada no ledger da epoch temporária, ciclos do manager, stop/fechamento e avaliação de outcome, com sentinelas confirmando que ledgers compartilhados não mudam. Isso permanece fixture e não substitui validação operacional. A auditoria inicial desta continuação encontrou a falta de promoção auditável; ela foi endereçada localmente pela ferramenta descrita acima. Foram alterados somente código, testes e documentação locais: nenhum estado remoto, controle, commit, push ou deploy foi alterado.

Continuação após essa auditoria: `--falcon-paper-epoch-activation` passou **13 testes**; após reforçar criação exclusiva de artefatos com acesso ancorado ao diretório persistente e `fsync`, repetiram-se `--falcon-paper-epoch` (**71 passed**) e `--falcon-paper-epoch-staging` (**9 passed**). A suíte `--paper-executor-idempotency` passou **70 + 17 subtests**, e `--falcon-paper-epoch-integration` **2 passed, 177 deselected** após o loader passar a exigir recibo. A suíte ampla `--paper-integrated-disk-guard-no-flask` passou **387**, **13 skipped**, **1 deselected** e **17 subtests** antes do último reforço de escrita exclusiva; os testes específicos da ativação passaram depois desse reforço. O módulo foi compilado com `py_compile`. Permanecem alterações locais não commitadas; a ferramenta nova não foi executada em ambiente persistente.

Reforço posterior da promoção: a inspeção identificou que processos simultâneos poderiam disputar a ativação de epochs distintas. Foi adicionada uma trava global exclusiva `.activation.guard` em `paper_epochs`; ela bloqueia preflight e novas tentativas se ficar após interrupção e só é removida depois de ativação e pós-checagem bem-sucedidas. Uma trava preexistente é preservada para revisão manual. Validação atual: `--falcon-paper-epoch-activation` **14 passed**, `--falcon-paper-epoch` **71 passed** e `--falcon-paper-epoch-staging` **9 passed**; o teste inclui trava global preexistente e falha parcial. `py_compile` e `git diff --check` foram repetidos após este reforço e passaram. Isso continua sendo código e fixtures locais; nenhuma trava ou epoch foi criada em `/data`.

Validação cruzada Linux/WSL, usando o runner offline que bloqueia chamadas externas e os diretórios temporários das fixtures: `--falcon-paper-epoch-activation` **14 passed**; `--falcon-paper-epoch` **71 passed**; `--falcon-paper-epoch-staging` **9 passed**; `--falcon-paper-epoch-integration` **2 passed, 177 deselected**; `--paper-executor-idempotency` **70 passed + 17 subtests**; suíte integrada `--paper-integrated-disk-guard-no-flask` **400 passed, 1 deselected + 17 subtests**. A suíte integrada Linux levou 91,37 s. Essa passagem cobre o ambiente POSIX local e fixtures, não o volume persistente real do Render ou o ciclo em conta Demo. Após estas execuções, `py_compile` e `git diff --check` foram repetidos e passaram. Não houve acesso a segredos, chamadas externas, mudança de LIVE, commit, push ou deploy.

Reconsulta Render read-only após os testes confirmou configuração inalterada: serviço `central-robos-bingx`, branch `codex/prod-wsgi-20261125`, Auto-Deploy Off, uma instância Standard, disco `/data` de 4 GB; deploy Live continua `dep-dcbkmv59fdbs73btf8cg` no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`. O código da epoch local continua fora desse SHA e portanto não está publicado. A integração não fornece o health autenticado nem Billing; uso somente o health e as capturas fornecidos pelo operador, sem afirmar frescor além do timestamp apresentado nelas. Não houve escrita externa.

Revisão direcionada atual do roteamento: `FALCON_PAPER_EPOCH_CONFIGURED` é decidido no startup; autoridade inválida não liga o Registry legado (`central_trade_registry=None`), `get_positions()` exige contexto e ledger da epoch, e `_falcon_process_paper_entry_serialized()` direciona o scanner ao executor da epoch. O loader exige ACTIVE, hash/recibo e flags PAPER/LIVE seguras. O próprio código informa que o contexto não certifica integração ponta a ponta. Reexecução offline Linux dos testes relacionados: `--falcon-management-safety` **179 passed**; `--falcon-events-redis` **14 passed**. Estes resultados sustentam guards locais, não provam ausência de writers externos/manuais, configuração de epoch no Render ou operação Demo. O rollout ainda requer restart/deploy para carregar alterações de ambiente/código; nenhum foi solicitado nesta rodada.

Reexecução atual do ciclo pessoal completo com a venv offline preexistente `cq-ccxt-4.5.88`, bloqueio de rede do runner e armazenamento temporário: `--personal-lifecycle-completeness` terminou com **938 passed, 1 skipped**, exit code 0 em **901,58 s**. A tentativa no Python do WSL não coletou os testes porque esse ambiente não tem `ccxt` nem `flask`; não instalei dependências e não conto essa tentativa como validação. Também tentei obter o health por navegador, mas a inicialização do runtime Computer Use falhou duas vezes com `failed to write kernel assets: The system cannot find the path specified`; o health autenticado não foi renovado por mim. Permanece como evidência operacional apenas a saída sanitizada que o operador forneceu, que mostrava `PAPER_STATE_FILES_MISSING` e reconciliação pendente.

Reconsulta read-only Render em 2026-12-10 01:04 UTC: serviço continua no branch `codex/prod-wsgi-20261125`, Auto-Deploy Off, uma instância Standard, disco `/data` 4 GB; deploy Live continua `dep-dcbkmv59fdbs73btf8cg`, SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`. O checkout local permanece na branch `codex/personal-falcon-safe-release-20261203`, no mesmo HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, com alterações rastreadas e não rastreadas preservadas; o diff de whitespace passou. A consulta Render não expõe Shell, health autenticado nem Billing, e não houve alteração externa.

Última evidência operacional fornecida pelo operador nesta conversa: health PAPER novamente `admission_ready=false`, `PAPER_STATE_FILES_MISSING`, latch presente e `reconciliation_required=true`; modos reportados seguem PAPER/dry-run e LIVE false. Portanto, não há base para executar a promoção nem declarar PAPER pronto. Captura financeira: pipeline **2/1.000 min**, cobrança pipeline **US$ 0,00** até então; captura de encargos mostra **US$ 17,04** acumulados e **US$ 53,25** projetados para dezembro. Isso não comprova custo zero total para deploy/reinício e é um retrato da captura, não consulta atual. Sem comando de promoção, deploy ou reinício recomendado agora.

### Evidência adicional fornecida pelo operador — leitura posterior do Shell

O operador forneceu uma leitura sanitizada mais recente do Shell, com `generated_at=10/12/2026 02:02:52`: `ok=false`, `admission_ready=false`, `admission_status=PAPER_STATE_FILES_MISSING`, mount verificado, arquivos de estado ausentes/inválidos e contagens/posições nulas. A reconciliação Falcon continua requerida. O latch está montado, presente e na versão esperada, mas `reconciliation_required=true` e sem `signal_identity_receipt`; o motivo continua sendo `accepted_signal_reconciliation`. Os modos reportados seguem `ENABLE_REAL_TRADING=false`, `BROKER_DRY_RUN=true`, `FALCON_MODE=paper`, PAPER habilitado e REAL/PILOT desabilitados. Isto é evidência transcrita pelo operador, não uma consulta independente minha.

Busca local somente-leitura pelos IDs `e659cc53c22b` e `9da00f53c369` nos módulos e testes relevantes não encontrou registro operacional. O único resultado para `e659cc53c22b` foi a menção documental desta busca histórica; não contém payload ou identidade canônica. Logo, nenhuma evidência nova reconcilia o sinal. Preservar latch e histórico em quarentena; não criar estado vazio, não promover/ativar epoch e não fazer deploy/reinício. A preparação local da nova epoch pode avançar separadamente, mas sua ativação em produção requer artefato versionado, isolamento provado, preflight e custo confirmado. LIVE permanece proibido pelo objetivo.

### Revalidação Render somente-leitura após definição do prazo

Workspace explicitamente identificado na conexão Render: Central Quant (`tea-d8gnnuojo6nc73ep3lg0`); lista compacta contém somente o serviço web `central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`). A configuração lida mantém branch `codex/prod-wsgi-20261125`, Auto-Deploy Off, uma instância Standard, disco persistente `/data` de 4 GB e health check `/healthz`. O deploy Live segue `dep-dcbkmv59fdbs73btf8cg`, commit `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; o candidate local continua com alterações não commitadas/não rastreadas e não está no deploy.

Métricas recebidas com amostras até `2026-12-10T02:13Z`: uma instância; CPU entre cerca de 0,20 e 0,44 unidade nas amostras consultadas; memória entre cerca de 741 e 970 MB. Latência HTTP p95 trouxe apenas três pontos (aprox. 4 ms, 166 ms e 4 ms), quantidade insuficiente para caracterizar estabilidade. Foram encontrados cinco registros 502 entre 5 e 8/dez, todos rotulados como request logs; não explicam a causa e não foram associados a erro da aplicação. Não se infere disponibilidade contínua a partir desses dados. Billing atual continua inacessível por esta conexão; os valores antigos de captura não devem ser tratados como custo atual.

Sequenciamento até o prazo solicitado: (1) preservar a quarentena legada e continuar validando localmente a nova epoch isolada; (2) antes de publicar, revisar o diff completo, confirmar Billing/custo e planejar a interrupção/rollback; (3) depois de release, fazer preflight e exercício PAPER controlado com Shell/health autenticado, posição/ordem Demo, entrada, gestão, stop, fechamento e reconciliação do estado ativo; (4) encerrar com relatório de evidências e pendências. Não houve push, deploy, restart, mudança de ambiente, escrita em `/data`/Redis ou ordem. A publicação não é considerada zero-downtime porque o serviço anexa disco persistente; Live e HTTP 200 não certificam prontidão PAPER. LIVE continua fora de escopo sem autorização nova, específica.

Revalidação focal local após o prazo: com `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py`, os gates `--falcon-paper-epoch-activation` passaram **14**, `--falcon-paper-epoch` **71**, `--falcon-paper-epoch-staging` **9** e `--falcon-paper-epoch-integration` **2 passed, 177 deselected**. Execução concluída em fixtures, sem rede, sem `/data`/Redis e sem ativar epoch. São regressões locais, não validação de produção.

Revisão do contrato do health e fixture correspondente (`test_epoch_admission_uses_isolated_state_when_shared_ledger_is_missing` em `tests/test_paper_executor_integrated_idempotency_v1.py`): mesmo com os arquivos compartilhados ausentes, o health geral conserva `ok=false`/`PAPER_STATE_FILES_MISSING`, enquanto campos específicos da Falcon podem indicar epoch isolada pronta se latch, arquivos, Registry, manager e integração forem válidos. Isso mantém os demais consumidores compartilhados bloqueados e não representa recuperação do histórico legado. No preflight após eventual ativação, consultar e avaliar os campos `falcon_paper_epoch_*` separadamente, além de registrar o status global; nunca usar só `ok` como substituto de ambos os contratos.

Reexecução focal adicional do runner isolado: `--paper-executor-idempotency` **70 passed, 17 subtests passed** e `--falcon-management-safety` **179 passed**. Ambas terminaram com exit code 0, sem rede e sem alterações em produção. Reforçam os contratos simulados de persistência/concorrência e manager fail-closed, não validam comportamento com dados ativos ou chamadas de exchange.

### Continuação local — identidade exata dos eventos PAPER da epoch — 2026-12-10

No mesmo checkout candidato, reforcei o writer/read path de eventos PAPER: com epoch configurada, a gravação só aceita `paper_epoch_id` igual ao contexto ativo e uma chave Redis do namespace daquele ID; `record_event` atribui a identidade do contexto quando ausente e bloqueia evento que já venha com ID divergente. `get_events` agora só expõe eventos PAPER cuja identidade e modo correspondem exatamente à epoch ativa, mantém incidentes globais não-PAPER e marca health inválido para linhas malformadas/divergentes. O histórico legado não foi lido para escrita nem alterado.

Adicionei regressões para gravação com ID ausente/divergente, stamping pelo contexto confiável e filtro das linhas lidas da chave da epoch. `pytest tests/test_falcon_events_redis_bounded_storage_v1.py` passou **16 testes**. A execução combinada do runner offline `--falcon-events-redis --paper-executor-idempotency --falcon-management-safety` terminou em 952,21 s com **477 passed, 1 skipped e 1 falha** em `test_runtime_drain_v1.py`: o teste esperava `leave_management_cycle()` no primeiro elemento do `finally`, mas a função libera antes o lock PAPER e chama `leave_management_cycle()` no item seguinte, ainda dentro do mesmo `finally`. Corrigi a verificação estrutural para percorrer todo o `finalbody`, sem alterar o manager. O teste corrigido do manager junto com a suíte de eventos passou **17/17**; isso confirma a falha como asserção frágil do teste, não como falha observada do cleanup. Não reexecutei a suíte combinada de 16 minutos após essa correção.

`git -c core.whitespace=cr-at-eol diff --check` passou. A sessão de controle visual do computador continuou falhando antes de enumerar janelas (`failed to write kernel assets: The system cannot find the path specified`), apesar da aba autenticada do Render estar visível dentro do Codex. Portanto não houve leitura/click por UI nem nova consulta Billing; a conexão Render API permanece sem endpoint de Billing. Nenhum deploy, restart, push, commit, escrita remota, alteração de controles ou ordem foi realizado.

Revisão adicional do produtor confirmou que `extra` podia tentar alterar `execution_mode`, ou carregar evento PAPER numa posição com epoch diferente. `record_event` agora restaura o modo declarado pela posição/runtime, rejeita `paper_epoch_id` divergente na posição ou no payload adicional e injeta o ID apenas quando a autoridade ativa existe e está íntegra. O teste cobriu tentativa de rotular PAPER como LIVE e IDs conflitantes; o teste de drenagem estrutural agora verifica todo o `finally`, inclusive após o release do lock PAPER. Revalidação focal atual: **17 passed** (manager drain + eventos), `py_compile` passou e `git -c core.whitespace=cr-at-eol diff --check` passou. A suíte combinada ampla não foi repetida após esses ajustes; sua execução anterior reportou 477 passed, 1 skipped e uma falha somente nessa asserção estrutural, que foi corrigida e passou isoladamente.

### Revalidação C3 e Writers — 2026-12-10

Reconsultei Render em modo somente leitura: `central-robos-bingx` está no workspace Central Quant, uma instância Standard, disco `/data` 4 GB, `autoDeploy=no`; o deploy Live listado segue no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`. O `gunicorn.conf.py` do snapshot define `workers=1`, `threads=16`, `preload_app=False` e recusa worker/preload divergente; a API Render confirma uma instância, não a ausência de qualquer processo auxiliar iniciado manualmente.

Recontagem AST no checkout candidato: **19** chamadas diretas para `save_registry` — 9 em `trade_registry.py` e 10 em `main.py`. O Registry mantém `_lock = threading.RLock()`; os callsites de `main.py` reusam o lock do Registry conforme os wrappers/métodos inspecionados. O coordinator C3 continua construído como `DORMANT` e a superfície de activation/recovery default-off. Runner local `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --registry-writers --c3-dormant-startup`: **478 passed, 1 skipped, exit 0**, em 928,04 s; runner bloqueia rede/subprocessos e os testes usam fixtures. A leitura da configuração e os testes apoiam manter C3 preservado e fora do caminho crítico: uma instância/um worker configurado e locks locais, sem segundo writer compartilhado demonstrado. Isso não prova que não haja writer manual/auxiliar externo, nem certifica contenção de produção. Nenhum signer foi criado, nenhuma âncora foi alterada e C3 não foi ativado.

### Continuação de revisão da epoch e Billing — 2026-12-09 23:31 UTC−3

No checkout ainda em `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, confirmei uma falha de isolamento: lifecycle e outcome validavam apenas `bot=FALCON` e `mode=PAPER`, não o `paper_epoch_id` exato da epoch ativa. Endureci ambos os módulos localmente para exigir o ID ativo; posição com ID ausente ou diferente agora invalida health e bloqueia atualização/avaliação sem gravação. Foram adicionadas regressões para lifecycle, leitura de saúde e avaliador, mantendo ledger compartilhado e latch legado intactos nas fixtures.

Validação offline após essa alteração: `--paper-executor-idempotency` **71 passed, 17 subtests passed**; `--falcon-paper-epoch` **71 passed**; `--falcon-paper-epoch-integration` **2 passed, 177 deselected**; `--falcon-management-safety` **179 passed**; `--falcon-paper-epoch-staging` **9 passed**; `--falcon-paper-epoch-activation` **14 passed**. Runner isolado, fixtures/arquivos temporários, sem rede ou acesso a `/data`/Redis do Render. `git -c core.whitespace=cr-at-eol diff --check` passou. O código continua local e não publicado.

O operador reconectou o plugin Render. A leitura read-only listou Central Quant (`tea-d8gnnuojo6nc73ep3lg0`) e o serviço `central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`), mas a integração não disponibiliza uma ferramenta de Billing/usage; a tentativa de seleção da workspace retornou `no workspace selected`, e as listagens read-only confirmaram workspace e serviço. Feedback de solicitação de suporte foi enviado ao Render, solicitando endpoint de leitura de encargos e uso.

Capturas do Dashboard enviadas às 23:31 de 09/12/2026 (horário local UTC−3) mostram: encargos acumulados do mês **US$ 17,23**, projeção de dezembro **US$ 53,25**, serviços **US$ 7,64**, pipeline **US$ 0,00**, banda **US$ 2,25** e assinatura **US$ 7,34**. Uso incluído de banda: **39,59 GB / 25 GB**; pipeline **2 / 1.000 min**. São evidências visuais recentes fornecidas pelo operador, não leitura API minha; projeção sujeita a alteração e o valor acumulado já ultrapassou a franquia de banda.

Revisão complementar identificou que o reader do log lifecycle validava bot/modo, mas não o ID da epoch. Agora ele rejeita cada evento do arquivo isolado cujo `paper_epoch_id` não corresponda ao contexto ativo; a regressão existente foi ampliada para cobrir ID divergente. `--paper-executor-idempotency` repetido após esse ajuste: **71 passed, 17 subtests passed**; `git -c core.whitespace=cr-at-eol diff --check` passou.

Nenhuma mudança Render, build, deploy, reinício, commit, push, escrita persistente ou ordem foi realizada. A epoch segue inativa em produção; `PAPER_STATE_FILES_MISSING` e latch de reconciliação continuam bloqueios remotos a validar com Shell/health autenticado. Conexão e captura Billing não substituem esses gates nem comprovam custo zero para deploy/reinício.

### Isolamento de sinais/trades Redis da epoch — 2026-12-10

Na revisão dos leitores/escritores Redis do Falcon, encontrei que o contrato de identidade aplicado anteriormente a `falcon:events` ainda não cobria `signals`/`trades`: o append aceitava linhas sem `paper_epoch_id`, o leitor podia expor linha legada ou de outra epoch, e `falcon_project_manual_close_outcome()` podia tentar projetar um outcome sem identidade da epoch. Reforcei localmente o contrato: leitores filtram e marcam health inválido para linhas fora do `bot/mode/epoch` esperado; `redis_set_json` e append só aceitam listas/linhas com PAPER e ID exato; projeção de fechamento exige ID e modo PAPER, e grava esses marcadores. Para append de sinais/trades da epoch, a leitura agora é strict: erro Redis recusa a gravação em vez de tratar falha como lista vazia e sobrescrever o histórico.

Foram acrescentados testes de quarentena em leitura, aceitação/rejeição de writer, falha de read sem write e ausência/ID divergente na projeção manual. `py -3.14 -m pytest -q tests/test_falcon_events_redis_bounded_storage_v1.py`: **21 passed**; runner offline `py -3.14 -I tests/run_falcon_pilot_minimal_offline.py --falcon-events-redis --falcon-paper-epoch-integration`: **478 passed, 1 skipped, exit 0 em 951,34 s**. `py_compile bots/falcon.py` e `git -c core.whitespace=cr-at-eol diff --check` passaram. Os testes usam fakes/fixtures e o runner bloqueia chamadas externas; nenhuma leitura ou escrita no Redis de produção ocorreu.

Isso fecha somente a fronteira local de histórico Redis `signals`/`trades`. Não prova a integração completa do Registry/outcome, a saúde do serviço atualizado, a epoch persistida ativa, nem operação PAPER em conta Demo. O serviço continua no commit Live `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; as mudanças continuam sem commit e não publicadas. Latch/histórico antigo, flags PAPER/LIVE e produção permaneceram inalterados.

Revalidação remota somente-leitura em 2026-12-10, após o trabalho local: Render ainda lista `central-robos-bingx`, workspace Central Quant, `autoDeploy=off`, uma instância Standard, disco `/data` 4 GB, branch `codex/prod-wsgi-20261125`; o deploy `dep-dcbkmv59fdbs73btf8cg` no SHA `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6` segue `live`. GET público atual retornou `/healthz` HTTP **200** (`HTTP_LIVE`) e `/livestatus` sem autenticação HTTP **401**. Isso confirma somente disponibilidade HTTP e proteção de auth não autenticada; não atualiza health PAPER autenticado, latch, estado Demo ou Billing. As novas alterações locais não estão no deploy. Nenhuma mutação externa foi executada.

### Idempotência vinculada à epoch — 2026-12-10

Na auditoria da fronteira scanner→executor, encontrei que a chave de idempotência do plano era derivada apenas do ID do sinal, embora o plano/posição já fossem roteados para arquivos por epoch. Agora o builder exige um `paper_epoch_id` em formato seguro, grava a epoch no payload e gera `FALCON-PAPER-EPOCH:<epoch_id>:<signal_id>`. O scanner passa o ID do contexto ativo. O executor valida que payload, modo PAPER e chave correspondem à epoch carregada e ao `signal_id`, antes do gate de persistência/escrita; plano de outra epoch é recusado.

Foram atualizados fixtures e acrescentadas regressões para o mesmo sinal em epochs diferentes e para chave de idempotência de outra epoch. Validação pytest dos seis módulos de sizing, scanner/gestão, executor, registry, staging e ativação: **351 passed, 17 subtests passed**. No runner isolado com guardas offline passaram: `--falcon-paper-epoch` (**77**), `--falcon-paper-epoch-integration` (**2 passed, 177 deselected**), `--falcon-paper-epoch-staging` (**9**), `--falcon-paper-epoch-activation` (**14**), `--falcon-management-safety` (**179**) e `--paper-executor-idempotency` (**72 passed, 19 subtests**). `py_compile` e `git -c core.whitespace=cr-at-eol diff --check` passaram. A bateria padrão do runner isolado de segurança (sem argumento de seletor; `--help` não é implementado e selecionou os 11 casos padrão) terminou com **478 passed, 1 skipped, exit 0 em 1.042,58 s**. As baterias usam guardas offline; todos os acessos externos permaneceram fora de escopo.

Esta alteração é local e não publicada. Ela fortalece identidade/idempotência entre epochs, mas não cria epoch em produção, não libera o latch legado e não prova entradas/fills/fechamentos em conta Demo. Nenhuma configuração, estado persistente remoto, chave Redis, deploy ou ordem foi alterada.
