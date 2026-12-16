"""Two CPU workers reuse exact Qwen attention state through Redis."""

from hashlib import sha256
from os import environ, getpid
from struct import pack
from time import perf_counter
from urllib.parse import urlsplit

import redis

MODEL = "Qwen/Qwen2.5-0.5B-Instruct"
MODEL_REVISION = "7ae557604adf67be50417f59c2c2f167def9a775"
CACHE_TTL_SECONDS = 600
TRIAGE_QUESTION = (
    "Que erro o APM registrou às 09:46 após o deploy? Responda somente com o nome e o código do erro."
)
FOLLOWUP_QUESTION = (
    "O snapshot inicial indica provedor de pagamento normal ou indisponível? "
    "Responda somente com uma dessas palavras."
)
NEW_EVIDENCE = (
    "Às 10:02 a engenharia executou o rollback do checkout. "
    "O volume de erros HTTP 503 voltou ao nível normal."
)
HANDOFF_QUESTION = (
    "Com essa evidência, qual teste o playbook exige antes de reimplantar? Responda em uma frase curta."
)
ASSISTANT_HEADER = "<|im_start|>assistant\n"

CONTEXT_SECTIONS = (
    (
        "Instruções do agente",
        "Você é o assistente da equipe de software. Responda em português. "
        "Use apenas o snapshot do APM e a evidência adicionada ao caso.",
    ),
    (
        "Memória da operação",
        "A versão 2.17.0 do checkout foi implantada às 09:40.",
    ),
    (
        "Playbook de incidentes",
        "Correlacione o início dos erros com o deploy e o estado das dependências. "
        "Se os erros HTTP 503 normalizarem após um rollback, execute o teste de fumaça do checkout antes de reimplantar. "
        "Se os erros continuarem, mantenha a investigação das dependências.",
    ),
    (
        "Snapshot do APM",
        "Às 09:46, a rota do checkout começou a emitir erros HTTP 503. "
        "O provedor de pagamento estava normal no snapshot inicial.",
    ),
)


def system_context():
    rows = "\n".join(
        f"Trace sintético {3100 + index}. Cluster demo-1; serviço checkout; versão 2.17.0. "
        "Rota /checkout respondeu HTTP 503 após o deploy. "
        "Cruzar horário, versão e dependências com o snapshot do APM."
        for index in range(int(environ.get("DEMO_TRACE_ROWS", "8")))
    )
    sections = [f"## {label}\n{excerpt}" for label, excerpt in CONTEXT_SECTIONS[:-1]]
    label, excerpt = CONTEXT_SECTIONS[-1]
    sections.append(f"## {label}\n{rows}\n\n{excerpt}")
    return "\n\n".join(sections)


def checkpoint_prompt():
    return (
        f"<|im_start|>system\n{system_context()}<|im_end|>\n"
        f"<|im_start|>user\n{TRIAGE_QUESTION}<|im_end|>\n"
    )


def prompt_suffix(step, previous_answer, followup_answer=None):
    if step == "triage":
        return ASSISTANT_HEADER

    history = f"{ASSISTANT_HEADER}{previous_answer}<|im_end|>\n"
    followup_turn = f"<|im_start|>user\n{FOLLOWUP_QUESTION}<|im_end|>\n"
    if step == "followup":
        return f"{history}{followup_turn}{ASSISTANT_HEADER}"
    if followup_answer is not None:
        history += f"{followup_turn}{ASSISTANT_HEADER}{followup_answer}<|im_end|>\n"

    return (
        f"{history}"
        f"<|im_start|>user\nNova evidência: {NEW_EVIDENCE}\n\n"
        f"{HANDOFF_QUESTION}<|im_end|>\n{ASSISTANT_HEADER}"
    )


STAGE_TEXT = {
    "request": "Requisição chegou ao worker",
    "lookup": "Consultando no Redis a chave do prefixo",
    "prefill": "Avaliando os tokens de entrada ainda não computados",
    "decode": "Gerando resposta com KV ativo na memória do worker",
    "store": "Gravando os tensores do prefixo no Redis",
}


def redis_client(url):
    return redis.Redis.from_url(
        url,
        socket_connect_timeout=0.5,
        socket_timeout=3,
        retry=redis.retry.Retry(redis.backoff.NoBackoff(), retries=0),
    )


def redis_target(url):
    location = urlsplit(url)
    if location.scheme == "unix":
        return location.path
    return f"{location.hostname or '127.0.0.1'}:{location.port or 6379}"


def milliseconds(start):
    return round((perf_counter() - start) * 1000, 2)


def cache_key(namespace, fingerprint):
    return f"kv-demo:{namespace}:qwen2.5-0.5b-{MODEL_REVISION[:7]}:{fingerprint}"


def stage(phase, message=None, **data):
    return {"type": "stage", "phase": phase, "message": message or STAGE_TEXT[phase], **data}


class Inference:
    def __init__(self, redis_url):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        torch.set_num_threads(int(environ.get("DEMO_THREADS", "2")))
        torch.set_num_interop_threads(1)
        dtype_name = environ.get("DEMO_DTYPE", "float32")
        self.dtype = {"float32": torch.float32, "bfloat16": torch.bfloat16}[dtype_name]
        self.model = AutoModelForCausalLM.from_pretrained(
            MODEL,
            revision=MODEL_REVISION,
            torch_dtype=self.dtype,
            use_safetensors=True,
            low_cpu_mem_usage=True,
            attn_implementation="sdpa",
            sliding_window=None,
        ).eval()
        self.tokenizer = AutoTokenizer.from_pretrained(MODEL, revision=MODEL_REVISION)
        self.stop_tokens = set(self.model.generation_config.eos_token_id)
        self.prefix_ids = self.tokenizer.encode(checkpoint_prompt(), add_special_tokens=False)
        fingerprint_data = dtype_name.encode() + pack(f"<{len(self.prefix_ids)}I", *self.prefix_ids)
        self.fingerprint = sha256(fingerprint_data).hexdigest()
        self.redis = redis_client(redis_url)

    def evaluate(self, token_ids, cache=None):
        ids = self.torch.tensor([token_ids], dtype=self.torch.long)
        return self.model.model(input_ids=ids, past_key_values=cache, use_cache=True)

    def warm_up(self):
        with self.torch.inference_mode():
            ids = self.tokenizer.encode("Olá.", add_special_tokens=False)
            self.evaluate(ids)

    def prefill(self, prefix_ids):
        return self.evaluate(prefix_ids).past_key_values.to_legacy_cache()

    def load_redis_prefix(self, key, token_count):
        from safetensors import SafetensorError
        from safetensors.torch import load

        started = perf_counter()
        try:
            payload = self.redis.get(key)
        except redis.RedisError:
            return None, 0, milliseconds(started), "Redis indisponível. O worker vai recomputar."
        elapsed_ms = milliseconds(started)
        if payload is None:
            return None, 0, elapsed_ms, None

        try:
            tensors = load(payload)
            config = self.model.config
            shape = (1, config.num_key_value_heads, token_count, config.hidden_size // config.num_attention_heads)
            cache = tuple(
                (tensors[f"{layer}.k"], tensors[f"{layer}.v"])
                for layer in range(config.num_hidden_layers)
            )
            if any(t.shape != shape or t.dtype != self.dtype for layer in cache for t in layer):
                raise ValueError("Layout de KV incompatível.")
            return cache, len(payload), elapsed_ms, None
        except (KeyError, SafetensorError, ValueError):
            return None, len(payload), elapsed_ms, "KV inválido no Redis. O worker vai recomputar."

    def write_redis_prefix(self, key, cache):
        from safetensors.torch import save

        payload = save({
            f"{index}.{kind}": tensor.contiguous()
            for index, layer in enumerate(cache)
            for kind, tensor in zip(("k", "v"), layer)
        })
        started = perf_counter()
        try:
            self.redis.set(key, payload, ex=CACHE_TTL_SECONDS)
        except redis.RedisError:
            return 0, milliseconds(started), False
        return len(payload), milliseconds(started), True

    def decode(self, prompt, cache, max_tokens):
        generated = []
        emitted = ""
        for index in range(max_tokens):
            outputs = self.evaluate(prompt, cache)
            cache = outputs.past_key_values
            # Only the final position is used to select the next token.
            token = self.model.lm_head(outputs.last_hidden_state[:, -1, :]).argmax().item()
            if token in self.stop_tokens:
                break
            generated.append(token)
            text = self.tokenizer.decode(
                generated, skip_special_tokens=True, clean_up_tokenization_spaces=False
            )
            # A multibyte character can straddle adjacent tokens.
            if index + 1 < max_tokens:
                text = text.rstrip("\ufffd")
            yield token, text[len(emitted):]
            emitted = text
            prompt = [token]

    def tokens(self, mode, step, previous_answer, followup_answer, max_tokens, namespace, worker):
        with self.torch.inference_mode():
            yield from self.generate(
                mode, step, previous_answer, followup_answer, max_tokens, namespace, worker
            )

    def generate(self, mode, step, previous_answer, followup_answer, max_tokens, namespace, worker):
        from transformers import DynamicCache

        started = perf_counter()
        yield stage("request", worker=worker, pid=getpid(), step=step)
        suffix_ids = self.tokenizer.encode(
            prompt_suffix(step, previous_answer, followup_answer),
            add_special_tokens=False,
        )
        key = cache_key(namespace, self.fingerprint) if mode == "redis" else None
        source = "miss" if key else "off"
        prefix_cache = None
        read_bytes = 0
        read_ms = 0.0
        warning = None

        if key:
            yield stage("lookup", key=key, redis_operation="GET")
            prefix_cache, read_bytes, read_ms, warning = self.load_redis_prefix(key, len(self.prefix_ids))
            if prefix_cache is not None:
                source = "redis"
            if warning:
                yield stage("lookup", warning, key=key, outcome="fallback")

        cached_tokens = len(self.prefix_ids) if prefix_cache is not None else 0
        input_tokens = len(self.prefix_ids) + len(suffix_ids)
        metrics = {
            "source": source,
            "cached_tokens": cached_tokens,
            "input_tokens": input_tokens,
            "prefill_tokens": input_tokens - cached_tokens,
            "redis_bytes": read_bytes,
            "redis_ms": read_ms,
            "redis_read_bytes": read_bytes,
            "redis_read_ms": read_ms,
            "key": key,
        }
        yield {"type": "cache", **metrics}
        yield stage("prefill", tokens=metrics["prefill_tokens"])

        new_prefix = key and prefix_cache is None and warning is None
        if new_prefix:
            prefix_cache = self.prefill(self.prefix_ids)

        if prefix_cache is None:
            prompt = self.prefix_ids + suffix_ids
            live_cache = None
        else:
            prompt = suffix_ids
            live_cache = DynamicCache.from_legacy_cache(prefix_cache)

        first_token_ms = None
        generated_tokens = 0
        for token, text in self.decode(prompt, live_cache, max_tokens):
            if first_token_ms is None:
                first_token_ms = milliseconds(started)
                yield stage("decode", ttft_ms=first_token_ms)
            generated_tokens += 1
            yield {"type": "token", "text": text, "token_id": token}

        generation_ms = milliseconds(started)
        written_bytes = 0
        write_ms = 0.0
        if new_prefix:
            from safetensors import SafetensorError

            yield stage("store", key=key, redis_operation="SET")
            try:
                written_bytes, write_ms, stored = self.write_redis_prefix(key, prefix_cache)
            except (RuntimeError, SafetensorError, ValueError):
                stored = False
            yield stage(
                "store",
                "Prefixo disponível para outro worker" if stored else "O Redis não gravou o prefixo",
                key=key,
                redis_operation="SET",
                redis_bytes=written_bytes,
                redis_ms=write_ms,
                outcome="stored" if stored else "fallback",
            )

        metrics["redis_bytes"] = read_bytes + written_bytes
        metrics["redis_ms"] = round(read_ms + write_ms, 2)
        yield {
            "type": "done",
            **metrics,
            "ttft_ms": first_token_ms,
            "total_ms": milliseconds(started),
            "generation_ms": generation_ms,
            "output_tokens": generated_tokens,
            "pid": getpid(),
            "redis_write_bytes": written_bytes,
            "redis_write_ms": write_ms,
        }


def worker_main(connection, worker, redis_url):
    try:
        try:
            engine = Inference(redis_url)
            engine.warm_up()
        except Exception as exc:
            connection.send({"type": "error", "message": f"Modelo indisponível no worker {worker}. {exc}"})
            return
        connection.send(
            {
                "type": "ready",
                "pid": getpid(),
                "prefix_tokens": len(engine.prefix_ids),
                "fingerprint": engine.fingerprint,
            }
        )
        while (command := connection.recv()) is not None:
            try:
                for event in engine.tokens(**command, worker=worker):
                    connection.send(event)
            except (EOFError, OSError):
                return
            except Exception as exc:
                connection.send({"type": "error", "message": f"O worker {worker} falhou. {exc}"})
    except (EOFError, OSError):
        pass
    finally:
        connection.close()
