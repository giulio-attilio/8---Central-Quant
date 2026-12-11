# Continuação da prontidão pessoal — 2026-12-07

## Estado do checkout

- Branch: `codex/personal-falcon-safe-release-20261203`.
- HEAD observado: `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`.
- O worktree já estava sujo antes desta atualização. Foram preservadas as
  alterações existentes em `tests/run_falcon_pilot_minimal_offline.py`,
  `tests/test_falcon_lifecycle_observation_projection.py`,
  `tests/test_falcon_signal_identity_v2_7a_1.py` e
  `docs/PERSONAL_READINESS_UPDATE_20261204.md`.
- Esta atualização altera somente este relatório; nenhum código foi alterado.

## Evidência Render somente leitura

Workspace confirmado: `Central Quant` (`tea-d8gnnuojo6nc73ep3lg0`). Serviço
`central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`):

- Deploy Live consultado: commit `c3752b50d5ec8a6ef047039243656a500fabc9ef`,
  concluído em `2026-12-06T01:10:08Z`.
- Uma instância Standard; disco persistente `/data` de 4 GB; Auto-Deploy Off.
- Health check configurado em `/healthz`.
- Start command: `GUNICORN_CMD_ARGS='' gunicorn -c gunicorn.conf.py
  central_wsgi:app`.
- `gunicorn.conf.py` fixa um worker `gthread`, 16 threads e
  `preload_app=False`; o hook de startup recusa worker count diferente de 1.
- Request logs recentes mostram `/healthz` respondendo 200 entre
  `2026-12-07T16:30Z` e `17:30Z`. Houve quatro requests 502 em horários que
  coincidem com conclusões de deploy entre 2 e 6/dez; a causa não foi
  determinada. Não apareceu erro de aplicação correspondente na consulta de
  erros. Uma tentativa HTTP direta deste ambiente falhou ao conectar; ela não
  prova indisponibilidade do serviço.
- Métricas recentes: uma instância estável, CPU aproximadamente 0,35–0,61
  unidades `cpu` nas amostras consultadas e memória aproximadamente
  0,78–0,98 GB. Não converti CPU em percentual porque o retorno não trouxe
  limite de CPU. São métricas de capacidade, não de saúde do executor.
- Não foram lidos valores de variáveis de ambiente, secrets, dados de `/data`
  ou estado da conta BingX. Não houve deploy, restart, mudança de ambiente,
  escrita ou ordem.

## Health PAPER e reconciliação histórica

Último resultado do Render Shell fornecido pelo operador nesta conversa
(07/dez): `PAPER_STATE_FILES_MISSING`, `admission_ready=False`,
`falcon_reconciliation_required=True`, latch presente e válido, motivo
`accepted_signal_reconciliation`; `ENABLE_REAL_TRADING=false`,
`BROKER_DRY_RUN=true`, `FALCON_MODE=paper`,
`CENTRAL_PAPER_EXECUTION_ENABLED=true` e
`CENTRAL_REAL_EXECUTION_ENABLED=false`. O Shell não foi acessado por MCP neste
turno, portanto estes campos continuam sendo evidência fornecida pelo operador,
não uma nova leitura independente.

O operador procurou a referência histórica `e659cc53c22b` nas chaves
`falcon:trades`, `falcon:events`, `falcon:signals`, `falcon:funnel` e
`falcon:positions` das bases Mini Falcon e `robo-sinais-bingx`, além da chave
`falcon:central_only_reconcile:tombstones:v1`; informou que não encontrou.
Uma busca local dessa referência nas duas raízes de projetos/snapshots
encontrou somente este contexto citado em
`cq-gunicorn-candidate-20261125/docs/PERSONAL_READINESS_CURRENT_20261130.md`,
não um registro operacional. Pastas de backup/snapshot de outubro não provam
que contenham o evento de 16/novembro. A página Backups observada na base
`robo-sinais-bingx` estava vazia e com backup diário desligado; isso não
descarta cópias locais ou outros backups ainda não verificados.

Conclusão: o sinal histórico não tem, até agora, fonte recuperável comprovada
com identidade canônica. A referência curta e a captura Telegram são contexto,
não substitutos para `signal_id`. Manter latch e admission fail-closed; não
criar ledger vazio, importar o registro, limpar latch ou liberar PAPER.

Comparação com a identidade factual disponível no checkout `1ecfa8a`: o
gerador requer setup, símbolo, lado, timeframe, data NY, timestamp e OHLC do
candle fechado, além de high/low/duração/início/fim do range ORB. A evidência
Telegram apresentada contém símbolo/lado, entrada, SL, TP50, horário de
abertura/encerramento e Ref, mas não esses fatos de nascimento. Portanto não há
base para calcular a identidade V2.7A.1 daquele evento; computar um hash dos
campos visíveis ou converter o Ref em `signal_id` seria uma identidade
inventada, não uma reconciliação.

Teste focal repetido no checkout, com `socket.connect`, `connect_ex` e
`create_connection` bloqueados: os quatro testes do recibo/gravador do latch
passaram (**4 passed, 17 deselected**, 1,39 s). Isso valida a lógica de
identidade prospectiva em armazenamento temporário; não altera nem valida o
latch persistido em produção.

## C3 — necessidade e testes atuais

Render confirma uma instância; a configuração e o código local fixam um único
processo Gunicorn com 16 threads. A fonte `trade_registry.py` usa um
`threading.RLock`; o lock compartilhado local é a alternativa proporcional
para os writers revisados. Os 19 callsites/wrappers não significam 19 writers
simultâneos. Não foi observada evidência de outro processo/instância/serviço
escrevendo o mesmo Registry.

Revalidação somente leitura em 2026-12-07: o inventário Render do workspace
Central Quant lista somente o serviço web `central-robos-bingx`; sua
configuração é uma instância, com disco persistente. A inspeção AST do checkout
conta 11 escopos de writer em `main.py` e 8 em `trade_registry.py`, cada qual
sob o lock Registry comum; `trade_registry.py` define esse lock como
`threading.RLock`. Isso confirma 19 escopos instrumentados, não 19 writers
independentes ou concorrência entre processos. O inventário Render não cobre
processos externos que não compartilhem essa workspace.

Validações no checkout acima, todas sem iniciar a aplicação nem acessar
produção:

- `tests/run_falcon_pilot_minimal_offline.py --registry-lock-audit`: **1
  passou, 101 desmarcados**, em 251,24 s; o filtro executa a verificação
  focada de que chamadas diretas a `save_registry` ficam sob o lock comum.
- `tests/run_falcon_pilot_minimal_offline.py --c3-dormant-startup`: **24
  passaram e 3 subtestes passaram**, exit code 0, em 1319,47 s. Verifica
  startup/estado default-off com fixtures; não prova contenção física em
  produção nem ausência de writers externos desconhecidos.
- `python -m pytest -q tests/test_main_c3_writer_scope_structure_offline.py`:
  **6 passaram** em 202,41 s. AST-only; confirma os escopos locais C3→lock
  para 11 writers de `main.py`, os 8 de `trade_registry.py` e o tipo
  `threading.RLock`.
  Repetido nesta continuação com `socket.connect`, `connect_ex` e
  `create_connection` bloqueados: **6 passaram**, exit code 0, em 77,54 s.
- `python -m pytest -q tests/test_c3_main_writer_source_anchors_offline.py`:
  **3 falharam** em 69,05 s. O harness retorna
  `FUNCTION_LINE_SHIFT_DENIED` e não verifica todos os escopos de coordenador;
  o terceiro teste esperava `COORDINATOR_SCOPE_DRIFT_DENIED`, mas foi bloqueado
  antes pela deriva de linhas. `main.py` e `trade_registry.py` não estavam
  modificados no worktree. Não atualizar âncoras apenas para tornar o teste
  verde: a falha deixa a prova estática de release incompleta.

Decisão atual: **não ampliar nem ativar C3 distribuído no caminho crítico**.
Os testes default-off e a topologia dão suporte a mantê-lo dormente; o teste
de âncoras falho impede tratar C3 como pronto para ativação. Reavaliar se surgir
evidência concreta de outro processo/worker, instância, serviço escritor ou
backend compartilhado. Não remover componentes C3 existentes.

## Pendências e limites

1. Recuperar fonte independente do sinal de 16/novembro com identidade
   canônica, ou manter este registro explicitamente não reconciliado por
   procedimento revisado. A pesquisa atual não achou backup operacional.
2. Obter leitura sanitizada atual de health/latch PAPER no Render Shell. O
   teste HTTPS autenticado de `/livestatus` foi concluído pelo operador com
   resultado 200; nenhuma credencial foi compartilhada. MCP Render não oferece
   Shell.
3. Corrigir/investigar a deriva do contrato C3 de âncoras sem mascará-la e
   repetir o teste correspondente se C3 voltar a ser necessário.
4. Verificar prontidão ponta a ponta, conta/ordens atuais e caminho HTTPS
   autenticado antes de qualquer conclusão operacional. O teste `/healthz`
   não prova ledger, positions, fills ou reconciliação.
5. Confirmar custo de pipeline antes de qualquer push/deploy; este turno não
   consultou Billing nem consumiu minutos de pipeline.

Controles permanecem sem alteração: `ENABLE_REAL_TRADING=false`,
`BROKER_DRY_RUN=true`, `FALCON_MODE=PAPER`, C3 dormente. Não há autorização
para LIVE.

## Atualização de verificação — 2026-12-07

O checkout foi revalidado sem alterações: branch
`codex/personal-falcon-safe-release-20261203`, HEAD
`1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, igual a
`origin/codex/prod-wsgi-20261125`. As três alterações de teste já existentes e
os documentos não rastreados foram preservados.

Render foi consultado em modo somente leitura no workspace Central Quant:
Auto-Deploy continua Off, mas o último deploy Live ainda é
`c3752b50d5ec8a6ef047039243656a500fabc9ef`; portanto o código em `1ecfa8a`
não foi comprovado em produção. O serviço está `standard`, uma instância, com
disco persistente `/data` de 4 GB. Não há ferramenta MCP de Billing nesta
conexão; custo de pipeline para um próximo deploy não foi comprovado como
zero, então nenhum deploy foi disparado.

Teste HTTPS externo somente leitura feito nesta atualização:
`/healthz` respondeu **200** e `/livestatus` sem autenticação respondeu
**401**. Isso confirma liveness e rejeição anônima, mas não testa autenticação
válida nem a saúde PAPER. Depois, o operador executou do Render Shell a chamada
HTTPS com Basic Auth e reportou `authenticated_livestatus_http=200`; nenhum
segredo foi exibido ou recebido.

Na continuação deste turno, o operador repetiu o teste autenticado e obteve
novamente HTTP 200. Revalidei `/healthz` externamente, somente leitura, com
HTTP 200. A API Render ainda mostra o deploy Live em
`c3752b50d5ec8a6ef047039243656a500fabc9ef`, diferente do checkout
`1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; portanto, a correção local que
persiste o recibo de identidade ainda não está comprovada no serviço ativo.

Prova externa adicional, somente leitura e sem autenticação: `/healthz`=200;
`/livestatus`, `/paper_integrated/health`, `/paperintegratedhealth`,
`/paperintegratedpositions`, `/paper_integrated/open` e `/paper_integrated/log`
retornaram todos **401**. Isso confirma que estas rotas operacionais amostradas
rejeitam acesso anônimo no serviço ativo; não é uma auditoria exaustiva de
todas as rotas, nem teste autenticado de conteúdo/health PAPER.

Ampliei a amostragem anônima para os 14 aliases GET de saúde/posições/log e
catálogo PAPER (`/paperlifecyclehealth`, `/paperhealth`, `/paperlifecyclepositions`,
`/paperpositions`, `/paperopen`, `/paperlifecyclelog`, `/paperlog`,
`/paperintegratedpositions`, `/paperintegratedopen`, `/paper/integrated/positions`,
`/paperintegratedhealth`, `/paperintegratedlog`, `/paper/routes`, `/paperroutes`):
todos retornaram **401** no serviço ativo. Isso amplia a evidência de rejeição
anônima, sem tornar a amostragem exaustiva de todas as rotas do app.

Na continuação seguinte, o conjunto local `tests/test_personal_http_auth_gate_v1.py`
foi repetido com `socket.connect`, `connect_ex` e `create_connection`
bloqueados: **171 passed**, exit code 0, em 29,75 s. Isso reforça a cobertura
do gate no checkout; a amostragem HTTPS acima é evidência separada do serviço
ativo e não transfere essa cobertura para o commit Live antigo.

Validação local reproduzível com `socket.connect`, `connect_ex` e
`create_connection` bloqueados no processo de teste, autoload de plugins e
cache pytest desativados: **228 passaram, 9 ignorados**, em 42,51 s. Inclui o
gate HTTP pessoal, identidade/recibo Falcon e persistência PAPER sob diretório
temporário. Os testes de latch isolam a escrita via fake; a escrita atômica em
temporário é coberta separadamente pelo conjunto de armazenamento. Isso não
equivale a restaurar nem inspecionar o disco de produção.

Na sequência, o conjunto focado do `tests/test_falcon_lifecycle_observation_projection.py`
foi repetido no mesmo modo offline: **11 passaram, 23 desmarcados**, em 19,44 s.
Inclui a passagem do objeto do sinal aceito ao writer do latch, persistência/
releitura em runtime novo e fail-closed quando diretório ou mount não estão
disponíveis. Parte das asserções adicionais está em alterações de teste ainda
não commitadas; não foi incluída no artefato remoto.

O runner `python -I tests/run_falcon_pilot_minimal_offline.py
--personal-lifecycle-completeness` falhou na coleta, pois o ambiente não tem
`ccxt` (3 módulos que importam `broker.py` não puderam ser importados). Sem
instalar dependências ou abrir rede, executei a seleção explícita
`--personal-lifecycle-no-ccxt`: **780 passaram, 1 ignorado**, exit code 0, em
1009,71 s. O próprio runner exclui 3 módulos de broker nessa seleção; entrada/
fill nesses módulos permanecem sem validação neste ambiente.

Foi encontrada uma venv local já existente com Python 3.11.9 e `pytest`, mas
com CCXT **4.5.94**, enquanto `requirements.txt` fixa **4.5.88** e essa versão
não está no cache local. Como validação complementar, o mesmo runner completo
`--personal-lifecycle-completeness` passou nessa venv com sockets/rede
bloqueados: **932 passaram, 1 ignorado**, exit code 0, em 362,33 s. É evidência
de compatibilidade com 4.5.94, não substituto da versão fixada nem prova de
integração operacional com a conta de produção.

Rechecagem local nesta continuação: a outra venv já disponível contém Python
3.14.5, pytest 9.1.1 e CCXT **4.5.89**; a venv complementar contém 3.11.9 e
CCXT **4.5.94**. `pip cache list` não mostrou artefato CCXT em nenhuma das duas.
Assim, a versão fixada **4.5.88** continua indisponível localmente; nenhuma
instalação nem chamada de rede foi feita.

Teste complementar nesta continuação: a mesma seleção completa
`--personal-lifecycle-completeness` passou na venv Python 3.14.5/CCXT 4.5.89,
com isolamento de dados temporário e bloqueio de sockets pelo runner: **932
passed, 1 skipped**, exit code 0, em 912,91 s. Somada à execução já registrada
com Python 3.11.9/CCXT 4.5.94 (932/1), amplia cobertura entre versões Python e
CCXT, mas não substitui um teste com o pin 4.5.88.

A nova função de recibo no commit `1ecfa8a` é futura e não reconstrói o recibo
ausente no latch histórico. O sinal de 16/novembro continua sem fonte
independente comprovada; não inferir `signal_id` a partir do Ref do Telegram,
não limpar o latch e não criar arquivos de estado vazios.

Pendências corrigidas nesta atualização: prova local offline de auth/recibo/
armazenamento, liveness/anônimo HTTPS e acesso HTTPS autenticado atualizados.
Permanecem abertas a leitura sanitizada PAPER/latch no Render Shell, fonte
canônica para a reconciliação histórica, prova de custo zero antes de deploy e
testes operacionais completos de entradas/fills/posições/stop/fechamento. Os
testes locais não provam segurança operacional de trading.

## Atualização adicional de monitoramento — 2026-12-07

O operador repetiu o teste autenticado e reportou `authenticated_livestatus_http=200`, sem expor credenciais. Request logs Render registraram um GET `/livestatus` com HTTP 200 às `18:31:23Z` (5.705 ms, 1.647 bytes) e um GET anônimo posterior com HTTP 401; IPs e conteúdo do corpo não foram copiados. O deploy Live continua sendo `c3752b50d5ec8a6ef047039243656a500fabc9ef`, Auto-Deploy Off e uma instância. Métricas de aproximadamente `18:32Z–19:32Z` mantiveram uma instância, CPU entre 0,30–0,54 unidades e memória entre 0,78–0,96 GB; isso é capacidade observada, não validação de PAPER. A consulta atual de logs de erro falhou com HTTP 503 (`log retrieval is currently unavailable`), portanto não há resultado novo para essa checagem.

## Testes do artefato exato que está Live — 2026-12-07

Para separar o código implantado do checkout sujo, exportei o commit Live
`c3752b50d5ec8a6ef047039243656a500fabc9ef` com `git archive` para uma pasta
temporária e executei os testes ali, sem tocar nos arquivos do checkout. Com
`socket.connect`, `connect_ex` e `create_connection` bloqueados:

- Autenticação HTTP, caminhos PAPER/storage e guardas de armazenamento:
  **192 passed, 9 skipped**, exit code 0, em 261,55 s.
- `python -I tests/run_falcon_pilot_minimal_offline.py
  --personal-lifecycle-completeness`: **928 passed, 1 skipped**, exit code 0,
  em 1.031,17 s.

Essas suítes pertencem ao snapshot Live, não à HEAD local. A execução usou a
venv já existente com CCXT 4.5.89; o requisito do projeto fixa 4.5.88, que não
foi encontrado no cache. Assim, a validação é offline e ampla, mas não prova o
pin exato, a conta BingX, o estado atual em `/data`, nem operações/fills reais.
O processo de teste terminou normalmente; a pasta temporária foi criada
isoladamente e não contém estado de produção.

## Revalidação final e diferença para a HEAD local — 2026-12-07

Após os testes longos, uma nova consulta somente leitura confirmou que o
Render continuava Live em `c3752b50d5ec8a6ef047039243656a500fabc9ef`, com
Auto-Deploy Off, uma instância e `/data` de 4 GB. Uma nova sondagem HTTPS sem
credenciais retornou `/healthz=200`, `/livestatus=401` e
`/paper_integrated/health=401`.

A comparação Git confirmou que a HEAD local `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`
é exatamente um commit à frente do SHA Live e igual ao ref remoto
`origin/codex/prod-wsgi-20261125`. Esse único commit adiciona um recibo
minimalista de identidade ao latch somente quando um sinal Falcon aceito já
tem identidade V2 consistente. O recibo não é assinatura, prova da fonte nem
autorização para limpar latch. É prospectivo e não reconstrói o sinal histórico
de novembro; portanto, publicar esse commit sozinho não resolveria a pendência
PAPER atual. O diff entre SHAs afeta 10 arquivos no total; três arquivos de
teste continuam modificados apenas no worktree e dois relatórios são não
rastreados. Nada foi commitado, enviado ou descartado.

## Tentativa de leitura autônoma de Shell e Billing — 2026-12-07

Após o operador retomar a tarefa, confirmei novamente o workspace `Central
Quant` e o serviço `central-robos-bingx`: o SHA Live continua `c3752b5`,
Auto-Deploy Off, uma instância e disco `/data` de 4 GB. O inventário MCP não
inclui ferramenta de Render Shell nem Billing; a ferramenta de variáveis lista
somente nomes e foi usada sem consultar valores. Tentei ler a UI do Render em
modo read-only pelas duas rotinas de computer-use disponíveis, mas ambas
falharam ao iniciar com `failed to write kernel assets: The system cannot find
the path specified. (os error 3)`. Não houve navegação, escrita ou alteração
de estado via UI. Portanto, health PAPER/latch atual e Pipeline Minutes de hoje
seguem dependentes de saída do Shell e da tela Billing, respectivamente.

## Health PAPER autenticado atual fornecido pelo operador — 2026-12-07

Às `23:21:54` (horário exibido pelo serviço), o operador consultou
`/paper_integrated/health` por HTTPS com autenticação Basic mantida apenas no
ambiente, e reportou HTTP 200 sem revelar credenciais. O retorno indica
`data_mount_verified=true`, mas `state_files_present=false`,
`state_files_valid=false`, `state_files_status=PAPER_STATE_FILES_MISSING`,
`admission_ready=false`, `ok=false` e contagens `null`. A trava Falcon está
ativa: `falcon_reconciliation_required=true`, status
`FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY`. O status de admissão prioriza
os arquivos PAPER ausentes; o bloqueio de reconciliação aparece como motivo
separado. Isso confirma que o mount `/data` foi validado, mas não existe ledger
PAPER admissível nesta leitura e o executor Falcon mantém o fail-closed em
memória. O operador não incluiu os campos `paper_execution_enabled` e
`real_execution_enabled` nessa resposta; não inferi seus valores.

Inspeção local do código em `1ecfa8a` confirmou que o estado Falcon em memória
bloqueia entradas antes de consultar o latch persistido. Mesmo que o latch
persistido estivesse ausente, `state_files_valid=false` ainda mantém
`admission_ready=false`. Não criar arquivos vazios nem limpar a trava como
atalho: falta fonte validada para reconstruir posições e `seen`.

## Revalidação da candidata e da diferença de produção — 2026-12-07

Antes desta atualização, confirmei a branch `codex/personal-falcon-safe-release-20261203`,
HEAD `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, igual ao ref remoto
`origin/codex/prod-wsgi-20261125`. O worktree permanece sujo: três testes
modificados e dois documentos não rastreados, preservados. `git diff --check`
passou.

No HEAD atual e nos testes locais modificados, o runner offline bloqueou
conexões de rede, DNS, HTTP, subprocessos e leitura de `.env`; os dados de teste
foram isolados em diretório temporário. Resultados:

- `--falcon-signal-identity`: **21 passed**, exit 0.
- `--falcon-lifecycle-projection`: **34 passed**, exit 0.
- `--personal-lifecycle-completeness`: **933 passed**, exit 0, em 262,72 s.
- `--registry-writers`: **102 passed**, exit 0.
- `--c3-dormant-startup`: **24 passed, 3 subtests passed**, exit 0.

Os testes não comprovam integração com a conta BingX, posições, fills ou estado
do Render. A suíte de writers também não prova que exatamente 19 writers
estejam ativos ou que escritores externos concorrentes tenham sido enumerados.
O serviço continua com uma instância, e a regressão C3 dormente passou; não há
evidência que justifique ativar C3 distribuído no caminho crítico pessoal.

Nova consulta somente de leitura ao Render mostrou `autoDeploy=off`, uma
instância e disco `/data` de 4 GB. O deploy atual `dep-dcabb7rm8hqs73as5590`
está `live` no SHA `c3752b50d5ec8a6ef047039243656a500fabc9ef`, finalizado em
`2026-12-06T01:10:08Z`. Portanto, produção ainda está um commit atrás do ref
remoto/HEAD `1ecfa8a`; essa instância não contém a melhoria de recibo de
identidade introduzida no commit atual. Não disparei deploy porque o saldo de
Pipeline Minutes não foi obtido nesta sessão e o custo zero não está confirmado.
Um deploy de `1ecfa8a`, por si só, tampouco recriaria a identidade ausente do
sinal histórico de novembro nem os arquivos de estado PAPER ausentes.

O health autenticado reportado pelo operador às `23:21:54` segue como evidência
operacional: HTTP 200, mount `/data` verificado, `PAPER_STATE_FILES_MISSING`,
`admission_ready=false`, contagens `null` e
`FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY`. Manter entradas PAPER
bloqueadas; não limpar latch, não criar ledger vazio e não ativar LIVE.

Próxima ação externa pendente: o operador deve conferir Render Dashboard →
Billing → Included Usage e informar o uso atual de Pipeline Minutes, além do
limite/tier em Build Pipeline. Os screenshots de 5/dez são históricos e não
confirmam o consumo após os builds de 5 e 6/dez. Só depois de custo zero
confirmado pode ser avaliado o deploy; permanece necessária uma fonte
canônica com identidade verificável para qualquer recuperação histórica PAPER.

## Monitoramento Render e tentativa de leitura de Billing — 2026-12-07

Nova leitura read-only de serviço e métricas do Render (janela aproximada
`22:39Z–23:39Z`) confirmou uma instância ativa, plano Standard, `/data` de 4 GB,
Auto-Deploy Off e deploy Live `c3752b5`. Métricas coletadas: CPU entre 0,42 e
0,61 unidades, memória entre aproximadamente 747 e 949 MB e `instance_count=1`
em todos os pontos. A série de requests retornada continha status HTTP 200; os
dois pontos disponíveis de p95 estavam entre 4,1 e 5,2 ms. Isso descreve
serving/recursos nesse intervalo, não prova health PAPER, auth de todas as
rotas, ausência de erros fora da amostra ou operação de trading.

O inventário de ferramentas Render continua sem ferramenta de Billing ou
Pipeline Minutes. A tentativa de ler o Dashboard pela automação de janela e
pela automação de navegador falhou em ambas com
`failed to write kernel assets: The system cannot find the path specified.
(os error 3)`; não houve navegação nem mudança de UI. Assim, o custo do próximo
build/deploy não pode ser comprovado como zero nesta sessão. Não solicitei logs
brutos de aplicação nesta verificação.

As referências oficiais atuais do Render confirmam que Auto-Deploy `Off`
exige deploy manual e que “Deploy a specific commit” mantém seleção explícita
do SHA; como o serviço tem disco persistente, o deploy não tem garantia de
zero-downtime. Nenhum deploy/restart foi acionado. Qualquer deploy candidato
deve primeiro confirmar a franquia atual de Pipeline Minutes e o custo máximo
antes de execução.

## Evidência adicional do operador e suíte de segurança — 2026-12-07

O operador consultou `/paper_integrated/health` autenticado no Render e
informou HTTP 200. O payload (timestamp `2026-12-07 23:21:54`) reporta
`ok=false`, `admission_ready=false`, `admission_status=PAPER_STATE_FILES_MISSING`,
`data_mount_verified=true`, `state_files_present=false`,
`state_files_valid=false`, contagens `null`,
`falcon_reconciliation_required=true` e
`falcon_reconciliation_status=FALCON_PAPER_RECONCILIATION_REQUIRED_IN_MEMORY`.
Isso confirma uma resposta HTTP saudável para a rota, não prontidão PAPER; os
`null` permanecem desconhecidos, não zero. Não limpar o latch nem fabricar
arquivos/contagens de estado.

No checkout `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, foi executado o runner
offline `tests/run_falcon_pilot_minimal_offline.py --personal-execution-safety`
com Python isolado `.offline-envs/cq-personal-py311-20261106`; resultado:
`524 passed in 286.08s`, exit code 0. É evidência de regressão sintética local,
não substitui teste de integração real nem valida a versão atualmente implantada.

Sem alterações de código, controles, serviço ou trading nesta etapa; nenhum
secret foi lido e nenhum commit/push/deploy foi executado. O bloqueio de estado
PAPER e o custo não confirmado de pipeline continuam pendentes.

## Comparação correta do artefato Live — 2026-12-07

O commit `c3752b50d5ec8a6ef047039243656a500fabc9ef` foi extraído com `git
archive` para diretório temporário e a suíte foi executada com o diretório de
trabalho explicitamente nessa extração: `--personal-execution-safety`,
`523 passed in 326.39s`, exit code 0. Uma tentativa imediatamente anterior
executou por engano no checkout atual; seu resultado não foi usado como prova
do Live. No checkout HEAD `1ecfa8a`, a mesma suíte havia passado com 524 casos.

O delta entre esses commits inclui persistência prospectiva de recibo mínimo
de identidade (versão e SHA-256) no latch, apenas quando o sinal recém-aceito
tem identidade e proveniência consistentes; o payload não grava ID, símbolo ou
fatos da operação. Esse ajuste não reconstrói nem libera o latch histórico já
existente sem identidade. O commit candidato continua não implantado, e esta
comparação offline não atesta comportamento da instância Render. Nenhuma ação
externa foi tomada; custo de pipeline segue não confirmado.

## Revalidação do estado Render — 2026-12-07

Render MCP somente leitura, usando o workspace `Central Quant`
(`tea-d8gnnuojo6nc73ep3lg0`) confirmado e o serviço
`central-robos-bingx` (`srv-d8rtuv9o3t8c73ehav5g`), retornou como último deploy
Live `dep-dcabb7rm8hqs73as5590`, commit
`c3752b50d5ec8a6ef047039243656a500fabc9ef`, finalizado em
`2026-12-06T01:10:08Z`. Logo, o `1ecfa8a` validado localmente continua não
implantado. Nenhuma configuração ou deploy foi alterado.

## Auditoria do caminho de recuperação do latch — 2026-12-07

Inspeção estática em `bots/falcon.py` encontrou apenas leitura/validação do
latch e persistência do latch; não há função ou endpoint de resolução/limpeza.
`paper_executor_integrated.py` bloqueia admission para qualquer latch válido
com `reconciliation_required=true`, inclusive se tiver
`signal_identity_receipt`; o teste
`test_health_exposes_effective_admission_limit_and_falcon_latch` confirma esse
comportamento. A identidade recém-adicionada serve para correlação futura, não
é atestado de reconciliação nem chave de desbloqueio.

Conclusão: não existe procedimento automático suportado no código atual para
resolver o latch histórico. Não apagar o arquivo, forçar `HEALTH` a falso ou
fabricar ledger/seen vazio. Com a fonte histórica apresentada incompleta, a
resolução exige fonte independente verificável ou uma decisão separada de
arquitetura para iniciar um novo epoch PAPER sem declarar o histórico
reconciliado; essa decisão ainda não foi implementada nem autorizada como
mudança de produção.

## Deploy validado e comparação Central x Mini — 2026-12-07

Com evidência do Dashboard de Billing (1/1.000 Pipeline Minutes usados;
Starter, 1.000 minutos incluídos; limite mensal de gasto US$ 5) e um único
serviço no workspace Central, foi acionado o deploy de `1ecfa8a` no serviço
`central-robos-bingx`. O deploy `dep-dcbkmv59fdbs73btf8cg` terminou `live` em
`2026-12-08T00:15:22Z`, no SHA esperado. Depois: `/healthz` HTTP 200;
`/livestatus` e `/paper_integrated/health` sem autenticação responderam 401;
nenhum erro de aplicação posterior ao startup foi encontrado. Houve dois
HTTP 502 em requests durante a troca da instância. A rota PAPER autenticada
não foi relida após o deploy; a última leitura anterior continuava
`PAPER_STATE_FILES_MISSING`/reconciliation required. Não acionar LIVE.

Para comparação somente de estado de deploy, os serviços Mini atuais são
`mini-falcon-paper`, `mini-donkey-paper` e `mini-paper-notifier`. Falcon e
Donkey estão `live` no SHA `663c86f` desde 26/nov; o notifier está `live` no
SHA `5431f2a` desde 25/nov. Nenhum erro de log foi retornado para os três
serviços desde 7/dez, mas não há nesta coleta health autenticado nem prova
independente de conta Demo/Live, execução ou gates de trading do Mini.
Inferência limitada: a Central está mais próxima tecnicamente por ser o
serviço diretamente conectado ao caminho de trading e agora estar no release
validado; ainda não está pronta por causa do estado PAPER bloqueado. O Mini é
uma stack PAPER separada e também não tem evidência atual suficiente para
considerá-la próxima de LIVE.

### Rechecagem pós-deploy e C3 — 2026-12-08

Leitura somente de Render confirma o deploy acima ainda `live` no SHA exato
`1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`; branch `codex/prod-wsgi-20261125`,
Auto-Deploy Off, uma instância, disco persistente `/data` de 4 GB, plano
Standard. `gunicorn.conf.py` fixa um worker `gthread` com 16 threads. O runtime
log registra uma única instância (`...-ftqzb`) e `LOCK OK -
central_telegram_polling`; isso confirma topologia observada, não prova todos
os locks de writers nem equivalência de estado.

O modelo de concorrência visto localmente usa `PAPER_STATE_LOCK` como
`threading.RLock`, `CENTRAL_RUNTIME_LOCK` como `threading.Lock` e locks locais
do Falcon; com um worker, não há evidência concreta atual de necessidade de
serialização distribuída para um operador. C3 permanece dormente. Reavaliar
somente se houver segundo worker/instância ou escritor externo concorrente.

Não executei a rota autenticada `/paper_integrated/health` após o deploy:
credenciais não foram lidas. A checagem pré-deploy mais recente ainda era
`PAPER_STATE_FILES_MISSING`, admission bloqueada e Falcon exigindo reconciliação
in-memory. A liberação de produção continua bloqueada; não apagar latch nem
criar ledger vazio. A única ação manual pendente neste checkpoint é executar
uma leitura sanitizada autenticada do health PAPER pós-deploy sem imprimir
credenciais. Mesmo health saudável não autoriza LIVE; faltam os gates de
integração/executação e validação operacional listados acima.

### Health pós-deploy e revalidação offline — 2026-12-08

O operador executou a leitura autenticada sanitizada após o deploy. Resultado:
`ok=false`, `admission_ready=false`, `PAPER_STATE_FILES_MISSING`, mount
verificado, arquivos de estado ausentes/inválidos, contagens `null` e
`falcon_reconciliation_required=true` com
`FALCON_PAPER_RECONCILIATION_REQUIRED`. Isso confirma o bloqueio após o
release; nenhuma ação de escrita em `/data` foi feita.

No checkout atual `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`, com a barreira
offline do runner ativa, `--registry-writers` passou (102 testes em 209,86 s)
e `--c3-dormant-startup` passou (24 testes, 3 subtestes em 382,60 s). A suíte
ampla `--personal-execution-safety` não coletou por falta do pacote `ccxt` no
Python local 3.14; Python 3.11 local também não tem `ccxt` nem `pytest`. Não
instalei dependências nem abri rede, conforme o requisito de validação offline.
Assim, os resultados anteriores desta suíte (registrados acima) não foram
reproduzidos neste ambiente nesta rechecagem.

Próxima etapa indispensável continua fora de um comando seguro automatizável:
obter uma fonte independente e verificável para a identidade/resultado do
sinal histórico aceito, ou aprovar separadamente um desenho de novo epoch PAPER
que não apague nem reescreva histórico. Até então, não limpar latch, não criar
ledger vazio e manter admissão PAPER bloqueada. A leitura atual não comprova
ausência de posições em exchange, nem autoriza teste Live.

Mais três revalidações offline no mesmo HEAD, sem rede: `--falcon-lifecycle-
projection` passou (34 testes); `--personal-http-auth` passou (253 testes);
`--paper-integrated-disk-guard-no-flask` passou (124 testes, 15 subtestes; 13
skips e 1 deselected); `--trading-mode-defaults` passou (9 testes). Portanto,
o conjunto reproduzido nesta sessão soma 522 testes aprovados, 15 subtestes
aprovados, 13 skips e 1 deselected, além da suíte C3 reportada acima. Esses
testes são offline/sintéticos e não substituem os testes de execução de conta
Demo nem evidência operacional de exchange.

O guard adicional `--live-position-risk-gate` também passou (48 testes em
510,50 s). Somado aos 522 testes dos outros grupos e aos 24 testes da suíte
C3, totaliza 594 testes aprovados nesta rechecagem; houve ainda 18 subtestes
aprovados, 13 skips e 1 deselected.

Reconsulta somente leitura aos logs Render de `00:15:30Z` a `00:49:15Z`:
nenhum log de aplicação em nível error e nenhuma request 5xx; requests
anônimas a `/livestatus` e `/paper_integrated/health` responderam 401. Isso
confirma a proteção de autenticação e ausência de erro HTTP nesse intervalo,
mas não altera o gate PAPER indicado pelo health autenticado.

Revalidação adicional no mesmo HEAD: `python -I
tests/run_falcon_pilot_minimal_offline.py --personal-lifecycle-no-ccxt`
passou com 780 testes e 1 skip em 900,49 s. A seleção do runner exclui
explicitamente três módulos dependentes de `ccxt`; portanto este resultado
amplia a evidência offline de lifecycle, mas não valida esses módulos nem
substitui execução em conta Demo. Não somar 780 aos 594 acima porque há
interseção entre as seleções. As alterações preexistentes no runner e nos
testes permaneceram intactas.

### Auditoria de estado Render e suíte completa com venv local — 2026-12-08

Consulta read-only atual ao workspace Central Quant confirmou apenas o serviço
`central-robos-bingx`; o serviço está ativo, uma instância, plano Standard,
disco `/data` de 4 GB, auto-deploy `off`, branch
`codex/prod-wsgi-20261125`, start command
`GUNICORN_CMD_ARGS='' gunicorn -c gunicorn.conf.py central_wsgi:app` e
`/healthz` configurado como health check. O deploy mais recente continua `live`
em `1ecfa8a02c4bb0b9b9bbbdf1fba78f4fb599eab6`. GET externo atual retornou
`/healthz` 200 e `/livestatus` anônimo 401. Logs de erro retornaram dois 502
na janela de troca da instância, em `00:15:08Z` e `00:15:22Z`; não houve 5xx
posterior na consulta da janela após o deploy. Esses checks não substituem o
health PAPER autenticado.

Uma primeira execução da suíte completa usou um venv com `ccxt 4.5.89`, em vez
de `ccxt==4.5.88` fixado em `requirements.txt`; por isso, dois testes falharam
somente na asserção de versão (`test_bingx_ccxt_stop_readback_contract_v1.py`).
Em busca offline posterior encontrei o venv
`.offline-envs/cq-ccxt-4.5.88` (Python 3.14.5, pytest 9.1.1, ccxt 4.5.88) e
wheel local. Repeti com o runner de rede bloqueada, sem instalar ou baixar
dependências: `--personal-execution-safety` passou com 524 testes em 1136,28
s. Esse resultado substitui as duas falhas ambientais da execução anterior.
A seleção distinta sem `ccxt` também passou 780/1 skip; não somar as contagens,
pois as seleções se sobrepõem.

Sem mudança em `/data` ou nos controles de trading. A admissão PAPER continua
bloqueada conforme a leitura autenticada do operador de 7/dez. Antes de
qualquer conclusão de prontidão, reler o health PAPER autenticado e resolver
a reconciliação histórica sem inventar identidade nem limpar latch.

Inspeção de causa no código confirma que `PAPER_STATE_FILES_MISSING` não é
falha de montagem: com o mount e os caminhos verificados, health reporta esse
estado quando `paper_integrated_positions.json` e/ou
`paper_integrated_seen.json` não existem. A admissão requer ambos como arquivos
válidos. `test_missing_position_ledger_blocks_without_initializing_or_logging`
verifica que uma entrada não inicializa ledger ausente;
`test_health_reports_missing_state_files_separately_from_empty_files` verifica
que ausência não é contada como zero posições. Criar `[]`/`{}` em produção
corrigiria o indicador superficial, mas violaria a invariante fail-closed e
ocultaria estado desconhecido. O bloqueio é intencional e exige reconciliação
ou desenho explícito de um epoch isolado, mantendo o histórico e o latch
legados intactos.

### Reexecução com dependência exata e consulta Render — 2026-12-08

A busca local encontrou `.offline-envs/cq-ccxt-4.5.88` e o wheel
`ccxt-4.5.88-py3-none-any.whl`; executei novamente
`python -I tests/run_falcon_pilot_minimal_offline.py
--personal-execution-safety` nesse venv. Resultado final: **524 passed**, sem
falhas, em 1136,28 s. O runner mantém rede bloqueada. Essa é a validação
completa offline desse grupo no HEAD atual; não se soma à seleção separada de
780 testes porque existe sobreposição.

Às `02:12Z`, consulta read-only confirmou que o serviço e o deploy
`dep-dcbkmv59fdbs73btf8cg` permanecem ativos no mesmo SHA `1ecfa8a` e em uma
instância; auto-deploy permanece off. A consulta de logs de error desde
`00:16Z` retornou vazia. Métricas amostradas mostraram uma instância,
aproximadamente 0,25–0,61 unidade CPU, cerca de 0,68–0,88 GiB de memória e
latência p95 observada de 3–4 ms em poucos pontos; amostra curta não prova
estabilidade contínua. Nenhuma configuração, disco ou ordem foi alterada.

Não consegui obter nova leitura autenticada de `paper_integrated/health` pelo
Shell do Dashboard: o inicializador de Computer Use falhou duas vezes com
`failed to write kernel assets: The system cannot find the path specified`,
inclusive após reset. Portanto o último health continua sendo o do operador
em 7/dez e não deve ser apresentado como health pós-deploy; essa leitura
sanitizada ainda requer o comando manual no Shell.
