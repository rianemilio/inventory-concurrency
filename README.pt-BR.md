# Estoque

API de gestão de estoque com foco em **concorrência e consistência**: o estoque nunca fica
negativo, pedidos com vários itens são atômicos e toda alteração de estoque é auditável.

> Em construção. O README completo (arquitetura, comparação das estratégias de lock,
> trade-offs, limitações conhecidas) vem na fase final. English version: [README.md](README.md).

## Início rápido

```bash
docker compose up --build      # ou podman-compose; API em http://localhost:8000 (docs em /docs), roda as migrations
make install                   # dependências de desenvolvimento (requer uv)
make lint typecheck test       # o que o CI roda
```
