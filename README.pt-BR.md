# Estoque

[![CI](https://github.com/rianemilio/inventory-concurrency/actions/workflows/ci.yml/badge.svg)](https://github.com/rianemilio/inventory-concurrency/actions/workflows/ci.yml)

API de gestão de estoque com foco em **concorrência e consistência**. O estoque nunca fica
negativo, pedidos com vários itens são atômicos, toda alteração de estoque fica registrada
num ledger auditável, e três estratégias de lock (pessimista, otimista e atômica) podem ser comparadas
com os mesmos testes e o mesmo benchmark.

English version: [README.md](README.md).

**Stack:** Python 3.12, FastAPI, SQLAlchemy 2.0 (async), asyncpg, PostgreSQL 16, Alembic,
pytest, Ruff, Pyright (strict).

![A página de demonstração rodando as quatro estratégias: 150 pedidos simultâneos para 100 unidades](docs/demo.png)

*A página de demonstração (veja [Página de demonstração](#página-de-demonstração)): 150 pedidos
simultâneos para 100 unidades, uma rodada por estratégia. A ingênua vende 50 a mais, a otimista
perde 118 pedidos por contenção, e a pessimista e a atômica vendem exatamente 100. Uma rodada
numa máquina: os tempos e as contagens da otimista variam.*

## O problema

Cem clientes clicam em "comprar" nas últimas dez unidades ao mesmo tempo. Uma implementação
ingênua de ler, checar e gravar lê `10` nas cem requisições, aceita todas e grava um número
errado: a loja vendeu estoque que não tinha. Este projeto existe para mostrar como evitar
isso, como provar com testes de concorrência reais e quanto cada solução custa.

O repositório inclui o *próprio bug* como experimento de controle
(`app/demo/naive.py`, não selecionável por `LOCK_STRATEGY`): o mesmo teste de concorrência
que passa nas três estratégias falha para a ingênua, porque ela confirma mais pedidos do que
havia unidades.

## Início rápido

```bash
make up                  # API + bancos, roda as migrations (Docker ou Podman, detectado sozinho)
# API em http://localhost:8000, documentação interativa em /docs

make install             # dependências de desenvolvimento (requer uv)
make check               # lint + tipagem estrita + todos os testes (o que o CI roda)
make bench               # compara as três estratégias de lock na sua máquina
```

Tudo precisa de um motor de contêineres para o PostgreSQL. O `make` usa `docker compose`
quando existe `docker` e `podman-compose` caso contrário. Os testes rodam contra um
**PostgreSQL de verdade** (nunca SQLite: o comportamento dos locks é diferente) na porta
5433, num banco descartável em tmpfs.

Exemplo:

```bash
curl -X POST localhost:8000/products -H 'content-type: application/json' \
  -d '{"sku": "MUG-1", "name": "Caneca", "price": "9.90", "initial_quantity": 10}'

curl -X POST localhost:8000/orders -H 'content-type: application/json' \
  -d '{"items": [{"product_id": 1, "quantity": 3}]}'
```

## API

| Método e rota | Descrição |
|---|---|
| `GET /health` | Liveness mais uma checagem do banco |
| `POST /products` | Cria um produto; `initial_quantity` vira um movimento `INITIAL`. `409` se o SKU já existe |
| `GET /products` | Lista (só ativos por padrão; `include_inactive`, `limit`, `offset`) |
| `GET /products/{id}` | Um produto (inclusive inativo) |
| `PATCH /products/{id}` | Altera `name`, `price`, `active`. Estoque e SKU são rejeitados com `422` |
| `DELETE /products/{id}` | Soft delete (`active = false`), idempotente |
| `POST /products/{id}/restock` | Entrada de estoque (movimento `RESTOCK`). Aceita o cabeçalho `Idempotency-Key`, veja [Idempotência](#idempotência) |
| `GET /products/{id}/movements` | Ledger do estoque, do mais novo ao mais antigo, paginado |
| `POST /orders` | Cria um pedido. `201` se confirmado; `409` com `order_id`, `status`, `reason`, `product_id` se foi registrado como `FAILED`; `422` para requisições inválidas. Aceita o cabeçalho `Idempotency-Key`, veja [Idempotência](#idempotência) |
| `GET /orders/{id}` | Pedido com itens (preço congelado) e total; um pedido falho mostra também `failure_reason` e `failure_product_id` |
| `POST /orders/{id}/cancel` | Cancela um pedido `PENDING` ou `CONFIRMED`: o estoque volta e, num `CONFIRMED`, o pagamento é estornado (`502` se o provedor falhar, e nada muda); `409` nos demais casos |

## Como um pedido é processado

```mermaid
sequenceDiagram
    participant C as Cliente
    participant S as OrderService
    participant DB as PostgreSQL
    C->>S: POST /orders
    Note over S: valida (duplicados, quantidade)
    S->>DB: Tx1: confere produtos, INSERT pedido PENDING + itens (preço congelado)
    DB-->>S: commit
    loop retry em conflito transitório (até 20, backoff + jitter)
        S->>DB: Tx2: SELECT pedido FOR UPDATE
        S->>DB: reserva estoque (estratégia) + movimentos ORDER
        S->>DB: cobra o pagamento, pedido = CONFIRMED
    end
    alt Tx2 commitou
        S-->>C: 201 CONFIRMED
    else sem estoque / pagamento recusado / retries esgotados
        Note over DB: Tx2 sofreu rollback: nada foi reservado
        S->>DB: Tx3: pedido = FAILED + motivo
        S-->>C: 409 FAILED (order_id, reason, product_id)
    end
```

Por que **três** transações e não uma? Se uma única transação sofresse rollback depois de
uma falha, o pedido `FAILED` seria desfeito junto. Queremos um registro durável do que o
cliente tentou, então a linha `PENDING` é commitada primeiro (Tx1) e a falha é gravada
depois do rollback da Tx2 (Tx3). O preço congelado (`unit_price`) mantém os pedidos antigos
intactos quando o preço de um produto muda depois.

### Cancelando um pedido

O cancelamento pega o mesmo primeiro lock da Tx2 (a linha do pedido), então um cancelamento
disputando com a confirmação do mesmo pedido se resolve bem nos dois sentidos. Um pedido
`PENDING` só muda de status: nada foi reservado nem cobrado. Um pedido `CONFIRMED` tem o estoque
devolvido e o pagamento estornado, nesta ordem: trava o pedido, devolve o estoque e chama o
provedor de pagamento **por último**. Tudo o que pode falhar do nosso lado já aconteceu e é
desfeito sem efeito externo; se o próprio estorno falha, o cancelamento inteiro é desfeito, então
o pedido continua `CONFIRMED` com o estoque ainda reservado, o cliente recebe um `502`, e cancelar
de novo é seguro. `charge` e `refund` usam o id do pedido como chave, e o contrato do gateway
exige que sejam idempotentes por pedido, então um estorno repetido depois de um resultado
desconhecido não paga duas vezes. O valor estornado é a soma dos preços congelados do pedido,
exatamente o que foi cobrado.

### Idempotência

Um cliente que tenta de novo depois de um timeout não pode criar um segundo pedido. O
`POST /orders` aceita o cabeçalho `Idempotency-Key` (de 1 a 128 caracteres de
`A-Z a-z 0-9 . _ : -`; um UUID é a escolha usual). O que uma chave repetida responde:

| Mesma chave, e... | Resposta |
|---|---|
| o pedido original foi confirmado ou cancelado | `201` com esse pedido como ele está agora, mais `Idempotent-Replayed: true` |
| o pedido original falhou (estoque, pagamento) | o mesmo `409` (mesmos `order_id`, `reason`, `product_id`) mais `Idempotent-Replayed: true`; nenhum segundo pedido `FAILED` |
| a requisição original ainda está rodando | `409` com `Retry-After: 1` |
| itens diferentes | `422`, nada muda |

Como ela se mantém correta sob concorrência: a chave é inserida na **mesma transação do
pedido** (Tx1) com `INSERT ... ON CONFLICT DO NOTHING`. Assim uma chave nunca existe sem o seu
pedido, uma queda não deixa uma chave apontando para o nada, e duas requisições simultâneas não
conseguem reivindicá-la: a segunda espera a primeira commitar e depois fica sabendo que perdeu.
A resposta é derivada do pedido, não guardada, então não pode divergir da verdade. Uma
requisição que a Tx1 rejeita (produto desconhecido ou duplicado) não consome a chave, e um erro
inesperado (uma falha do banco) a libera, já que o pedido está fechado e nada foi reservado: o
retry recomeça do zero.

O que vale saber: as chaves são globais, porque o projeto não tem contas, então os clientes
devem usar chaves aleatórias (um UUID). Para tentar de novo depois de uma falha, envie uma
chave **nova**: a falha é a resposta registrada para a sua chave, mesmo que o estoque volte
depois. As chaves são esquecidas depois de `IDEMPOTENCY_TTL_HOURS` (24 por padrão).

O `POST /products/{id}/restock` aceita o mesmo cabeçalho, com um contrato mais simples: uma chave
repetida não soma o estoque de novo e devolve o produto como ele está agora (com
`Idempotent-Replayed: true`); a mesma chave com outro produto ou outra quantidade dá `422`. Um
restock não cria pedido, então as suas chaves ficam numa tabela própria e valem por endpoint: a
mesma string usada num pedido e num restock não colide. A chave é inserida na mesma transação que
soma o estoque, então não existe o caso "ainda rodando", e um restock que falha (produto
desconhecido, limite de estoque) desfaz a chave junto e não a consome.

### Pedidos que ficaram PENDING

A Tx1 commita o pedido como `PENDING` antes de a Tx2 começar, então uma queda no meio o deixaria
assim para sempre. Uma tarefa em segundo plano, o *reaper*, iniciada com a aplicação, roda a
cada `REAPER_INTERVAL_SECONDS` (60) e marca como `FAILED`, com um motivo `Expired: ...`, os
pedidos que continuam `PENDING` depois de `PENDING_TIMEOUT_SECONDS` (300).

- **Nenhum estoque é devolvido**: o estoque só é tirado dentro da Tx2, na transação que
  confirma o pedido, então um pedido `PENDING` nunca reservou nada.
- **Ele nunca expira um pedido que está sendo processado.** Seleciona com
  `FOR UPDATE SKIP LOCKED`: um pedido que uma Tx2 ou um cancelamento está segurando é pulado, e
  vários reapers (vários workers) nunca pegam o mesmo pedido. Se uma Tx2 lenta chegar depois da
  expiração, ela encontra o pedido não mais `PENDING` e aborta sem tirar estoque.
- **O timeout precisa ser maior que a Tx2 legítima mais lenta**, retries incluídos.
- **Ele expira os pedidos em vez de terminá-los**: o cliente que criou o pedido já foi embora,
  e cobrá-lo depois o surpreenderia.

A mesma tarefa apaga as chaves de idempotência mais antigas que o TTL.

### Modelo de dados

```mermaid
erDiagram
    products ||--o{ order_items : "vendido em"
    orders ||--|{ order_items : "contém"
    products ||--o{ stock_movements : "ledger de"
    orders |o--o{ stock_movements : "causado por"
    orders ||--o| idempotency_keys : "tem chave"
    products |o--o{ orders : "causou falha em"
    products {
        bigint id PK
        varchar sku UK
        varchar name
        numeric price "CHECK >= 0"
        int available_quantity "CHECK >= 0"
        int version "incrementada a cada mudança de estoque"
        bool active "soft delete"
    }
    orders {
        bigint id PK
        varchar status "PENDING CONFIRMED CANCELLED FAILED"
        varchar failure_reason
        bigint failure_product_id FK
        timestamptz created_at
        timestamptz updated_at
    }
    order_items {
        bigint order_id PK
        bigint product_id PK
        int quantity "CHECK > 0"
        numeric unit_price "preço congelado"
    }
    stock_movements {
        bigint id PK
        bigint product_id FK
        int delta "CHECK <> 0"
        varchar reason "INITIAL RESTOCK ORDER CANCELLATION"
        bigint order_id FK
        timestamptz created_at
    }
    idempotency_keys {
        varchar key PK "escolhida pelo cliente"
        varchar request_hash "sha256 dos itens"
        bigint order_id FK
        timestamptz created_at
    }
    restock_idempotency_keys {
        varchar key PK "escolhida pelo cliente"
        varchar request_hash "sha256 do produto e da quantidade"
        bigint product_id "não é chave estrangeira"
        timestamptz created_at
    }
```

**Invariante:** para cada produto, `SUM(stock_movements.delta) = available_quantity`, e uma
alteração de estoque e o seu movimento são sempre gravados na mesma transação. Os testes
conferem isso de três formas independentes (a coluna, a soma do ledger, e entradas menos a
quantidade dos pedidos `CONFIRMED` calculada a partir de `order_items`).

O banco é a última linha de defesa, independente do código da aplicação: restrições `CHECK`
rejeitam estoque negativo, preço negativo, movimento vazio e quantidade não positiva, e a
chave primária composta de `order_items` rejeita o mesmo produto duas vezes no mesmo pedido.

## Estratégias de lock

Escolha com `LOCK_STRATEGY=pessimistic|optimistic|atomic`. As três implementam a mesma interface
`StockReserver` (`reserve`, `release`, `restock`) e passam nos mesmos testes.

**Pessimista** (padrão): `SELECT ... FOR UPDATE` em todos os produtos do pedido, depois
confere e debita. Pedidos concorrentes para um produto fazem fila no lock da linha, então a
conferência e o débito nunca se intercalam. Simples e sempre correta; o custo é esperar
enquanto outro segura o lock.

**Otimista**: nenhum lock é segurado enquanto decide. Lê `(quantidade, versão)` e executa um
único comando atômico:

```sql
UPDATE products SET available_quantity = available_quantity - :q, version = version + 1
WHERE id = :id AND version = :seen_version AND available_quantity >= :q
```

Zero linhas atualizadas significa que alguém alterou o produto antes. (O próprio `UPDATE`
ainda pega o lock da linha até o fim da transação, então tentativas concorrentes na *mesma*
linha fazem fila no PostgreSQL mesmo aqui; veja a próxima seção.) O código relê para
separar falta real de estoque (falha de negócio, nunca repetida) de corrida perdida (a Tx2
inteira é refeita depois de um backoff exponencial com jitter total, até `MAX_RETRIES`
vezes).

**Atômica**: confere e debita num único comando, sem leitura prévia e sem versão:

```sql
UPDATE products SET available_quantity = available_quantity - :q, version = version + 1
WHERE id = :id AND available_quantity >= :q
```

Sob `READ COMMITTED`, um `UPDATE` concorrente da mesma linha espera o primeiro terminar e
reavalia o `WHERE` contra a versão mais nova da linha já commitada. Como o teste "há estoque
suficiente?" e o débito são o mesmo comando, nada pode se intrometer entre os dois, então
nenhuma atualização se perde sem precisar de coluna de versão. Zero linhas atualizadas só
pode significar que realmente não há estoque, então não há o que repetir. Ela foi acrescentada
depois que as medições abaixo mostraram a estratégia baseada em versão desabando numa linha
muito disputada.

**Evitar deadlock:** a linha do pedido é sempre travada primeiro, depois os produtos em ordem
crescente de id (a atômica também atualiza as linhas nessa ordem). Pedidos `(A, B)` e `(B, A)` fazem fila em vez de travar um ao outro (há um
teste com 100 deles ao mesmo tempo).

### Benchmark

`make bench`: 100 pedidos simultâneos de uma unidade num único produto, mediana de 7
execuções (as contagens são da última execução). Medido numa máquina de 8 núcleos com WSL2 e
PostgreSQL 16 no Podman; trate os números absolutos como indicativos e as proporções como a
parte interessante.

| Cenário | Estratégia | Tempo | Confirmados | Sem estoque | Contenção | Retries |
|---|---|---|---|---|---|---|
| 100 pedidos, estoque 10 | pessimista | 1191 ms | 10 | 90 | 0 | 0 |
| 100 pedidos, estoque 10 | otimista | 2848 ms | 10 | 90 | 0 | 317 |
| 100 pedidos, estoque 10 | atômica | 1518 ms | 10 | 90 | 0 | 0 |
| 100 pedidos, estoque 100 | pessimista | 1800 ms | 100 | 0 | 0 | 0 |
| 100 pedidos, estoque 100 | otimista | 9019 ms | 75 | 0 | 25 | 1409 |
| 100 pedidos, estoque 100 | atômica | 1788 ms | 100 | 0 | 0 | 0 |

O que tirar disso:

- As três estratégias mantêm o estoque e o ledger consistentes. O que muda é o custo e,
  para a otimista, quantos pedidos ela perde.
- **Pessimista e atômica se comportam de forma parecida** e nunca repetem: as duas só fazem
  fila na linha. Com estoque de sobra empatam (1800 contra 1788 ms); com pouco estoque a
  atômica foi uns 25% mais lenta aqui, o que não investiguei.
- **A otimista é a exceção num único produto muito disputado.** Quando há estoque de sobra,
  todo pedido pode ter sucesso, então todo perdedor tenta de novo (1409 retries para 100
  pedidos), ela fica cinco vezes mais lenta e pode **falhar pedidos por contenção**: um
  pedido perde mais corridas do que o limite de retries permite e é registrado como `FAILED`
  com um motivo que *não* é "estoque insuficiente". Isso varia de rodada para rodada (25 de
  100 aqui, 0 numa anterior) e cresce rápido com o número de pedidos simultâneos: com 150
  pedidos para 150 unidades e o `MAX_RETRIES=20` padrão, só 37 a 44 pedidos foram
  confirmados em seis rodadas (o estoque ficou consistente, mas cerca de 110 vendas se
  perderam). Subir `MAX_RETRIES` para 200 confirmou os 150, ao preço de uns 25 s contra 2,2 s
  da pessimista.
- A otimista compensa quando os conflitos são **raros** (muitos produtos, poucos compradores
  em cada): nenhum lock é segurado enquanto decide e quase todo `UPDATE` funciona de primeira.
  Este benchmark mede de propósito o oposto, o caso mais difícil.

## Página de demonstração

Uma única página (HTML e JavaScript puros, sem build) para ver a corrida acontecer em vez de
só ler sobre ela:

```bash
ENABLE_DEMO=true make up         # ou: ENABLE_DEMO=true make run
# depois abra http://localhost:8000/demo
```

Escolha a estratégia, o estoque inicial e o número de pedidos simultâneos (padrão: 100
pedidos para 10 unidades) e aperte **Run**, ou **Compare all four** para rodar as quatro em
sequência. Cada execução acrescenta uma linha com as contagens de confirmados e falhos, o
tempo, os retries e um veredito. Com a pessimista, a otimista e a atômica você obtém
exatamente 10 pedidos confirmados e um ledger consistente (tente 150 pedidos para 150
unidades para ver a otimista perder pedidos por contenção, sinalizado no veredito, enquanto a
atômica confirma todos); com a **ingênua** você obtém bem mais de 10 confirmados para 10
unidades, e o ledger deixa de explicar o estoque.

É só para demonstrações locais: fica desligada a menos que `ENABLE_DEMO=true`, roda uma
rajada por vez, limita a rajada a 150 pedidos, e cada execução cria um produto temporário e
apaga ele (e os pedidos dele) no final. O mesmo runner (`app/demo/runner.py`) alimenta o
`make bench`.

### Por que a otimista desaba numa linha muito disputada

Medido com a demo (otimista, `MAX_RETRIES=20`, estoque igual ao número de pedidos, de modo
que todo pedido poderia ter sucesso; uma rodada por coluna, então a forma é estável mas os
números exatos variam):

| Pedidos simultâneos | 20 | 40 | 60 | 80 | 100 | 120 | 150 |
|---|---|---|---|---|---|---|---|
| Confirmados | 20 | 40 | 60 | 75 | 53 | 49 | 37 |
| Tempo | 0,6 s | 1,6 s | 2,8 s | 5,4 s | 7,3 s | 9,2 s | 12,1 s |

Há um precipício entre 60 e 80, e depois dele **mais concorrentes confirmam menos pedidos**.
O que os logs e o `pg_stat_activity` mostram durante uma rajada de 150 pedidos:

- De 80 a 137 sessões do banco esperam o lock de uma mesma linha (`Lock / tuple`) ao mesmo
  tempo, com uma única sessão segurando. Todas as tentativas fazem fila na linha do produto.
- Uma tentativa leva então uns 0,5 s, e não os poucos milissegundos do trabalho em si, e o
  backoff (dezenas de milissegundos) é desprezível perto da fila.
- Quando uma tentativa finalmente pega o lock, quase sempre descobre que outra já mudou a
  versão, então falha e vai para o fim da fila. Cada pedido tem 21 tentativas, que duram uns
  10 s, e nesse tempo só uns 40 pedidos passam. Todo pedido que não ganhou fez exatamente 20
  retries e desistiu a até um segundo dos outros.

Então a perda é aritmética, não azar: é definida pelo orçamento de retries e pelo tamanho da
fila, não pelo estoque, e por isso o resultado quase não muda de uma rodada para outra. A
pessimista também faz fila na linha, mas cada pedido passa pela fila uma vez e sai; a
otimista passa até 21 vezes, quase sempre para ouvir que precisa tentar de novo. Subir
`MAX_RETRIES` para 200 confirma os 150 (em uns 25 s).

A estratégia atômica elimina a causa em vez de contorná-la: ela não tem versão em que perder
a corrida, então com os mesmos 150 pedidos para 150 unidades confirma todos em uns 2,4 s e
sem nenhum retry, como a pessimista (60 pedidos: 0,9 s, 100 pedidos: 1,5 s).

## Testes

```bash
make test        # tudo (sobe e migra o banco de teste)
make test-unit   # só os testes que não precisam de banco
```

- `tests/unit`: validação, retry e backoff (com relógio e aleatoriedade injetados), logging.
- `tests/integration`: a API HTTP e as restrições do banco contra um PostgreSQL de verdade.
- `tests/concurrency`: pedidos realmente simultâneos com um pool de 120 conexões, para que
  cada pedido tenha a sua própria conexão:
  - 100 pedidos para 10 unidades nas três estratégias: exatamente 10 confirmados, 90 falhos
    por falta de estoque, nenhum `PENDING` sobrando, ledger igual ao estoque;
  - o reserver ingênuo como experimento de controle (ele vende a mais);
  - ordem de lock cruzada, cancelamento disputando com a confirmação do mesmo pedido,
    restock disputando com pedidos, e uma bateria mista seguida da conferência do invariante
    de três formas;
  - um teste de ponta a ponta menor via HTTP.

## Configuração

Variáveis de ambiente (ou um arquivo `.env`, veja `.env.example`):

| Variável | Padrão | Significado |
|---|---|---|
| `DATABASE_URL` | PostgreSQL local | URL async do SQLAlchemy |
| `DB_POOL_SIZE`, `DB_MAX_OVERFLOW` | 10, 10 | Pool de conexões |
| `LOCK_STRATEGY` | `pessimistic` | `pessimistic`, `optimistic` ou `atomic` |
| `MAX_RETRIES` | 20 | Tentativas extras depois de um conflito transitório |
| `RETRY_BASE_DELAY_MS` | 5 | Base do backoff (dobra a cada retry, limitado a 250 ms) |
| `LOG_LEVEL`, `LOG_FORMAT` | `INFO`, `json` | `json` ou `text` |
| `REAPER_ENABLED` | `true` | Roda a tarefa que expira pedidos presos e chaves de idempotência antigas |
| `REAPER_INTERVAL_SECONDS` | 60 | De quanto em quanto tempo ela roda |
| `PENDING_TIMEOUT_SECONDS` | 300 | Idade a partir da qual um pedido `PENDING` é expirado (maior que a Tx2 mais lenta) |
| `IDEMPOTENCY_TTL_HOURS` | 24 | Por quanto tempo uma `Idempotency-Key` é lembrada |
| `ENABLE_DEMO` | `false` | Serve `/demo` e `POST /demo/run` (só para demonstrações locais) |

## Observabilidade

Os logs são um objeto JSON por linha. Toda linha gerada durante uma requisição leva o seu
`request_id` (tirado de `X-Request-ID` quando o cliente manda um valor razoável, gerado caso
contrário, e devolvido na resposta), e toda linha sobre um pedido leva o seu `order_id`, de
modo que um pedido pode ser seguido da requisição até os retries e o resultado.

## Estrutura do projeto

```
app/
  api/        camada HTTP: routers, tratamento central de erros, middleware, dependências
  domain/     modelos, enums, erros de domínio
  services/   OrderService (Tx1/Tx2/Tx3, cancelamento, idempotência), StockService (restock,
              histórico), reaper (expira pedidos presos), produtos
  stock/      interface StockReserver, estratégias pessimista, otimista e atômica
  payment/    interface PaymentGateway e uma implementação simulada
  demo/       runner de rajadas, a estratégia ingênua e a página de demonstração (ENABLE_DEMO)
  db/         engine e sessões, retry com backoff
migrations/   Alembic
scripts/      benchmark (usa o runner da demo)
tests/        unit, integration, concurrency, support
```

## Limitações conhecidas

São cortes de escopo deliberados, não descuidos:

- **O pagamento roda dentro da Tx2**, com os locks das linhas seguros, então um provedor
  lento atrasa outros pedidos dos mesmos produtos. Um sistema real reservaria, soltaria os
  locks, cobraria e confirmaria ou compensaria. Além disso, um retry depois da cobrança
  (deadlock ou falha de serialização) cobraria de novo, e o mesmo vale para uma Tx2 que morre
  depois de cobrar: a própria cobrança precisa de uma chave de idempotência (o id do pedido
  serviria), e nada estorna uma cobrança cuja Tx2 morreu antes de confirmar o pedido. O estorno
  tem a mesma limitação: roda sob o lock da linha do pedido.
- **Pedidos presos são expirados, não terminados.** O reaper os marca `FAILED`; nunca os
  completa, e não consegue estornar uma cobrança feita por uma Tx2 que depois morreu (ponto
  anterior).
- **A idempotência cobre o `POST /orders` e o restock.** As outras escritas são seguras de
  repetir por si só: um cancelamento repetido é um `409` (o pedido já está cancelado), uma
  criação repetida de produto é um `409` no SKU único, um `PATCH` ou `DELETE` repetido não muda
  mais nada. As chaves são globais por endpoint, já que não há contas, e são esquecidas depois
  de 24 horas.
- **Uma única linha muito disputada é um teto de vazão para toda estratégia:** elas
  serializam nela (esperando, ou repetindo no caso da otimista). Fragmentar o estoque dos produtos
  muito disputados seria o próximo passo.
- **A otimista pode falhar pedidos por contenção** depois de esgotar os retries (veja o
  benchmark).
- Sem autenticação, rate limiting, cache ou réplicas de leitura; uma instância de PostgreSQL
  com isolamento `READ COMMITTED` e locks explícitos.

## Licença

MIT, veja [LICENSE](LICENSE).
