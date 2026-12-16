# Redis como KV cache de inferência

Acompanhe três perguntas no mesmo incidente de checkout. Gabriel faz a triagem e o acompanhamento no worker A. A Engenharia assume o ticket no worker B. Os dois processos compartilham pelo Redis o KV do contexto inicial.

## Rodar a demo

Instale o Docker com Compose. A demo usa CPU e a imagem pode ser construída para Linux arm64 ou amd64. O primeiro build baixa as dependências. Na primeira inicialização, o app baixa cerca de 1 GB de pesos do modelo público [Qwen2.5-0.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct). As próximas execuções reutilizam o cache do Docker e o volume do modelo.

```sh
git clone https://github.com/gacerioni/redis-kv-cache-demo.git
cd redis-kv-cache-demo
docker compose up --build
```

Abra [127.0.0.1:8080](http://127.0.0.1:8080) quando a API estiver pronta. O Redis fica em `127.0.0.1:6380`. Para atualizar depois, rode `git pull` e suba o Compose novamente. Para subir com `run` em vez de `up`, use `docker compose run --build --rm --service-ports app`. Encerre com `docker compose down`.

## O que mostrar

1. Clique em **Começar a triagem**. Assim que a pergunta aparecer, envie para o worker A. O modelo identifica o `HTTP 503` e grava no Redis o KV do prefixo inicial.
2. Prepare a pergunta sobre o provedor de pagamento. Gabriel continua no worker A, que recupera o KV da mesma chave e processa a nova parte da conversa.
3. Prepare o handoff para a Engenharia. O worker B recebe as respostas anteriores, a evidência do rollback e a pergunta sobre o que testar antes de reimplantar. Ele lê o mesmo prefixo no Redis e gera a própria resposta.

Cada pergunta aparece sendo digitada e espera seu envio. No fim, **Ver resumo da jornada** mostra a gravação inicial e as duas leituras. Use **Reiniciar** para repetir o roteiro desde a triagem.

```text
Gabriel · A     [contexto operacional + pergunta inicial]
Gabriel · A     [mesmo prefixo] [resposta inicial + pergunta de acompanhamento]
Engenharia · B  [mesmo prefixo] [histórico do ticket + rollback + pergunta nova]
                      ↑
                 KV via Redis
```

Os valores gravados são os tensores K e V que o modelo calculou para o prefixo de entrada. A chave inclui um hash dos IDs dos tokens. O Redis guarda os tensores como binário `safetensors`, com TTL de 10 minutos. Dentro de cada geração, o próprio worker mantém o KV ativo em memória enquanto produz os próximos tokens.

**Primeiro token** mostra o TTFT medido no worker. A medição inclui a leitura do cache e o `prefill` quando aplicáveis. Para medir o efeito do cache no mesmo prompt, envie `POST /api/generate` com `step: "handoff"` duas vezes após a triagem. Mantenha `previous_answer`, `followup_answer` e `max_tokens` iguais. Compare `mode: "off"` com `mode: "redis"` usando as métricas no evento `done`. A latência do laboratório é medida em CPU.

## Configuração

Os padrões funcionam sem `.env`. Para alterar, copie `.env.example` para `.env`.

| Variável | Padrão | Uso |
| --- | --- | --- |
| `APP_PORT` | `8080` | Porta local da interface e da API |
| `REDIS_PORT` | `6380` | Porta local publicada pelo container Redis |
| `REDIS_INTERNAL_PORT` | `6380` | Porta do Redis na rede do Compose |
| `REDIS_URL` | `redis://redis:6380/0` | Endpoint da demo. Use `rediss://` se o seu endpoint exigir TLS |
| `DEMO_THREADS` | `2` | Threads de CPU por worker |
| `DEMO_TRACE_ROWS` | `8` | Volume de evidências sintéticas no contexto |
| `DEMO_DTYPE` | `float32` | Precisão do modelo. Use `bfloat16` se a CPU suportar |

A demo usa o Redis local por padrão. Opcionalmente configure um endpoint Redis Cloud acessível pelos containers via `REDIS_URL` na `.env`. O botão **Reiniciar** remove as chaves do laboratório. Use um banco dedicado para testes e mantenha credenciais fora do Git.

## Da demo ao serving em GPU

A demo usa Transformers e dois processos de inferência em CPU. No serving em GPU, o vLLM pode usar o conector do LMCache para compartilhar blocos de KV entre réplicas. O SGLang também tem integração com LMCache no modo multiprocesso em versões compatíveis. Um gateway como LiteLLM é opcional e faz o roteamento de requisições. [Guia do LMCache para vLLM e SGLang](https://docs.lmcache.ai/getting_started/quickstart.html), [Matriz vLLM e LMCache](https://docs.lmcache.ai/getting_started/compatibility.html), [LiteLLM com vLLM](https://docs.litellm.ai/docs/providers/vllm)

Redis funciona como armazenamento externo L2 para o LMCache. Redis Cloud é uma opção gerenciada com conector, autenticação, TLS e acesso de rede compatíveis. O reuso reduz o trabalho de `prefill` quando é mais barato recuperar o KV do que recalculá-lo. Em GPU, compare TTFT e capacidade por réplica com o cache local já habilitado. [LMCache com Redis e Redis Cloud](https://redis.io/blog/get-faster-llm-inference-and-cheaper-responses-with-lmcache-and-redis/), [Adaptador L2 com TLS](https://docs.lmcache.ai/mp/l2_storage/valkey.html)

O lab usa uma chave para o prefixo inteiro. O vLLM trabalha com blocos, permitindo reaproveitar os blocos completos que coincidem desde o começo da entrada. O LMCache também oferece o CacheBlend, uma configuração específica para reaproveitamento de trechos fora do prefixo com recomputação seletiva. [Prefix caching no vLLM](https://docs.vllm.ai/en/stable/design/prefix_caching/), [CacheBlend](https://docs.lmcache.ai/kv_cache_optimizations/cacheblend.html)
