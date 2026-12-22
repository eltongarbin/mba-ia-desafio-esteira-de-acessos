# Esteira de acessos Nimbus

A API recebe pedidos de admissão e desligamento em português, valida os fatos com o diretório Nimbus via MCP e aplica os acessos calculados pela política. O Gemini é usado apenas para extrair fatos do texto; o modelo não escolhe permissões.

## Arquitetura

O caminho de uma solicitação é coordenado por `esteira/api.py` (`create_request`, `answer_pending` e `_process`):

1. **Extração factual — `esteira/agent.py`.** `PedidoExtraido` (linha 16) limita a saída a tipo, pessoa, time, cargo e nível. `extrair_pedido` (linha 42) usa um `LlmAgent` Gemini com `output_schema`; a instrução proíbe decidir ou sugerir acessos. O agente não tem ferramentas de escrita.
2. **Validação pelo diretório — `esteira/diretorio.py`.** `Diretorio` (linha 20) conecta ao endpoint Streamable HTTP e chama somente as ferramentas MCP de consulta. `_validate_admission` (`esteira/api.py`) valida time, cargo e nível; `_validate_termination` (`esteira/api.py`) obtém do diretório os dados autoritativos da pessoa ativa. Fatos ausentes ou não reconhecidos geram uma pendência de RH antes de qualquer escrita.
3. **Cálculo determinístico — `esteira/politica.py`.** `Policy.resources` (linha 42) compõe a união dos blocos universais, do time e do nível, removendo repetições. `partition` (linha 66) separa recursos sensíveis conforme a política. Identidades sem regra explícita são rejeitadas.
4. **Workflow — `esteira/workflow.py`.** `_validate_and_calculate` (linha 64) recalcula os recursos a partir de time e nível validados e ignora listas de acesso vindas do modelo. O `Workflow` (linha 232) executa quatro ramos — e-mail, GitHub, chat e nuvem — e os reúne em `JoinNode`. `_finish` (linha 183) verifica que todos os ramos retornaram e agrega falhas. A admissão chama primeiro `stage="nao_sensiveis"`; os recursos sensíveis ficam pendentes para o gestor. Após aprovação persistida, uma nova execução do workflow processa somente `stage="sensiveis"`. A recusa conclui sem concedê-los. O desligamento executa a revogação completa, inclusive para recursos sensíveis.
5. **Acesso aos simuladores — `esteira/sistemas_client.py`.** `SistemasClient.grant` (linha 153) e `revoke` (linha 337) implementam as operações para cada serviço, reconciliam o estado via leitura e registram chamadas e resultados. O chat recebe uma chave estável `Idempotency-Key`; o GitHub usa `PUT`; para a nuvem, que não oferece idempotência, o cliente consulta as atribuições antes de repetir uma escrita ambígua e remove atribuições pelos IDs exatos. Em desligamentos, o workflow amplia a cobertura da política com os inventários por e-mail do GitHub, chat e nuvem.
6. **Estado e trilha — `esteira/persistencia.py`.** `Store` (linha 32) persiste pedidos, estado, operações, pendências e auditoria em SQLite. `consume_pending` (linha 206) consome uma pendência vigente em transação, evitando que respostas simultâneas ou repetidas sejam aplicadas duas vezes. `trail` (linha 370) devolve os eventos em ordem.

A espera humana não depende de uma sessão em memória do ADK nem de uma pausa nativa do workflow. A pendência, os fatos validados e a autorização do gestor ficam no SQLite; quando a API recebe a resposta, inicia uma nova execução ADK usando esse estado persistido. Assim, a espera por resposta sobrevive ao reinício da API. A API também mantém um worker de recuperação que procura periodicamente pedidos `processando` sem pendência humana ativa e com lease ausente ou expirado; o claim impede dois workers de retomarem simultaneamente o mesmo pedido. A recuperação usa a identidade autenticada persistida e não inventa ator para pedidos legados sem identidade.

## Garantias

1. **A política decide os acessos.** `esteira/politica.py:36-77` valida time e nível, deriva os recursos dos blocos da política e os separa por sensibilidade. `esteira/workflow.py:64-105` aceita somente a identidade validada e recalcula os recursos no servidor. O agente não produz nem autoriza permissões.
2. **Nada sensível sem aprovação.** `esteira/api.py:585-604` executa primeiro os não sensíveis e cria a pendência com gestor e recursos sensíveis. `esteira/api.py:634-701` valida e registra a decisão, retomando somente após aprovação. Como defesa adicional, `esteira/workflow.py:91-101` exige aprovação verdadeira persistida antes de qualquer concessão sensível, inclusive em execução direta do workflow.
3. **Uma única concessão ou revogação efetiva.** `esteira/sistemas_client.py:93-96` deriva chave estável para o chat; `:153-300` consulta o estado antes de conceder e reconcilia respostas ambíguas, e `:337-479` confirma ausência antes de concluir revogações. Na nuvem, a remoção usa os IDs das atribuições encontradas (`:481-559`); não se repete um `POST` ambíguo sem antes verificar o estado desejado. O progresso por recurso é persistido em `esteira/persistencia.py:261-368`.
4. **Quatro sistemas em paralelo.** `esteira/workflow.py:232-240` define os ramos por sistema e o `JoinNode`. `_finish` (`esteira/workflow.py:183-229`) exige resultados dos quatro sistemas antes de considerar a etapa concluída. As chamadas assíncronas dos ramos são executadas pelo grafo do ADK.
5. **Desligamento sem sobra e sem afetar outras pessoas.** `_validate_termination` (`esteira/api.py`) usa a identidade autoritativa retornada pelo diretório; `esteira/workflow.py` calcula a cobertura pela política e a amplia com inventários por e-mail do GitHub, chat e nuvem. `SistemasClient.revoke` (`esteira/sistemas_client.py`) reconcilia e confirma a ausência dos recursos; atribuições de nuvem, inclusive duplicatas, são removidas individualmente por ID. A integração local verifica a limpeza completa do alvo e a preservação dos acessos de outra pessoa.

A trilha inclui recebimento e estruturação do pedido, consultas MCP, perguntas e respostas humanas, aprovação/recusa, intenção e resultado das operações e chamadas HTTP aos simuladores. Os eventos são persistidos no SQLite por `Store.audit` (`esteira/persistencia.py:99-107`) e consultados pela rota `GET /pedidos/{pedido_id}/trilha` (`esteira/api.py:709-713`).

### API

A API escuta em `http://localhost:8000` e expõe:

- `POST /pedidos` com `{"texto": "..."}` para abrir e processar um pedido;
- `POST /pedidos/{pedido_id}/respostas` com `{"pendencia_id": "...", "resposta": {"texto": "..."}}` para responder ao RH, ou `{"resposta": {"aprovado": true}}` / `false` para decisão do gestor;
- `GET /pedidos/{pedido_id}` para consultar situação, pendência, pedido estruturado e acessos;
- `GET /pedidos/{pedido_id}/trilha` para consultar auditoria.

As rotas de consulta e resposta retornam `404` para pedido inexistente; uma pendência inexistente ou obsoleta retorna `409`. Repetir uma resposta já consumida com o mesmo conteúdo normalizado retorna o estado atual do pedido sem reaplicar a decisão nem reexecutar o processamento; uma resposta diferente para a mesma pendência retorna `409`. Respostas com formato inválido são rejeitadas com `422`. `POST /pedidos` aceita `Idempotency-Key`: uma repetição idêntica do mesmo ator retorna o pedido existente sem reprocessá-lo; reutilizar a chave com outro texto retorna `409`. Sem o cabeçalho, a API deduplica pelo texto normalizado e pelo ator autenticado.

Todas as rotas exigem `Authorization: Bearer <token>`. A API valida a assinatura pelo JWKS configurado, `iss`, `aud`, `exp` e `nbf`, usando algoritmos assimétricos. Identidade é vinculada a `(issuer, subject)`, e não é aceita no corpo da requisição. O solicitante, o gestor designado (com e-mail OIDC verificado correspondente) ou RH/auditoria/admin conforme o caso podem consultar o pedido e sua trilha. Respostas de RH e pedidos de desligamento exigem papel configurado de RH/admin; decisões de acesso sensível exigem o gestor designado com e-mail verificado. A configuração OIDC está detalhada abaixo.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior;
- [`uv`](https://docs.astral.sh/uv/);
- uma chave do Google AI Studio habilitada para usar o modelo Gemini configurado.

Configure localmente estas variáveis (por exemplo, em um arquivo `.env` na raiz, que não deve ser versionado):

| Variável | Padrão/uso |
| --- | --- |
| `GOOGLE_API_KEY` | Obrigatória; chave local do Google AI Studio. Não a coloque no Git. |
| `GEMINI_MODEL` | Opcional; padrão `gemini-2.5-flash`. |
| `NIMBUS_MCP_URL` | Opcional; padrão `http://localhost:8765/mcp`. |
| `NIMBUS_SISTEMAS_URL` | Opcional; padrão `http://localhost:8100`. |
| `NIMBUS_DB_PATH` | Opcional; padrão `var/esteira.sqlite3`, relativo à raiz do repositório. |
| `OIDC_ISSUER` | Obrigatória; issuer HTTPS esperado no token. |
| `OIDC_AUDIENCE` | Obrigatória; audience esperada pela API. |
| `OIDC_JWKS_URL` | Obrigatória; endpoint JWKS confiável (HTTPS, exceto loopback em desenvolvimento). |
| `OIDC_ALLOWED_ALGORITHMS` | Opcional; padrão `RS256`; somente algoritmos assimétricos `RS*`, `PS*` ou `ES*`. |
| `OIDC_RH_ROLES` | Opcional; padrão `rh,admin`; papéis que podem responder pendências de RH e abrir desligamentos. |
| `OIDC_AUDITOR_ROLES` | Opcional; padrão `auditor,admin`; papéis com leitura de qualquer pedido e trilha. |
| `OIDC_ADMIN_ROLES` | Opcional; padrão `admin`. |
| `OIDC_ROLES_CLAIM` | Opcional; padrão `roles`; claim que contém os papéis. Aceita string ou lista de strings. |
| `OIDC_EMAIL_CLAIM` | Opcional; padrão `email`. |
| `OIDC_EMAIL_VERIFIED_CLAIM` | Opcional; padrão `email_verified`; só o booleano `true` habilita o e-mail para autorização. |
| `OIDC_JWKS_CACHE_SECONDS` | Opcional; padrão `300`; duração positiva do cache de chaves JWKS. |

A API carrega o `.env` local com `python-dotenv`. Para configurar sem arquivo, exporte `GOOGLE_API_KEY` e as três variáveis OIDC obrigatórias no ambiente antes de iniciar a API. Não exponha o serviço fora de uma rede confiável sem HTTPS no proxy de entrada e configuração OIDC de produção.

### Instalação e execução

Na raiz do repositório:

```bash
uv sync
```

Inicie cada serviço em um terminal separado, também a partir da raiz:

```bash
uv run nimbus-sistemas
```

```bash
uv run nimbus-diretorio
```

Com os dois serviços disponíveis, inicie a API:

```bash
uv run nimbus-api
```

A API fica disponível em `http://localhost:8000`; o simulador de sistemas, em `http://localhost:8100`; e o diretório MCP, em `http://localhost:8765/mcp`.

Exemplo de pedido:

```bash
curl -X POST http://localhost:8000/pedidos \
  -H 'Authorization: Bearer <OIDC_ACCESS_TOKEN>' \
  -H 'Idempotency-Key: hire-carla-2026-001' \
  -H 'Content-Type: application/json' \
  -d '{"texto":"Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
```

Use o `pedido_id` retornado para consultar o estado ou a trilha:

```bash
curl -H 'Authorization: Bearer <OIDC_ACCESS_TOKEN>' http://localhost:8000/pedidos/ID_DO_PEDIDO
curl -H 'Authorization: Bearer <OIDC_ACCESS_TOKEN>' http://localhost:8000/pedidos/ID_DO_PEDIDO/trilha
```

A validação manual do estado dos simuladores pode ser feita com os endpoints administrativos documentados no desafio e com o verificador fornecido, por exemplo:

```bash
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

O endpoint MCP é somente leitura; a solução não lê diretamente o arquivo de diretório nem importa código dos sistemas simulados. As escritas nos simuladores podem demorar; falhas não confirmadas após reconciliação e retentativas limitadas resultam em situação `falhou`, em vez de serem reportadas como sucesso.
