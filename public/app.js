const byId = (id) => document.getElementById(id);
const output = byId("output");
const responseSurface = byId("response-surface");
const historyBody = byId("history-body");
const stepNodes = [...document.querySelectorAll("[data-step]")];

const steps = [
  {
    id: "triage", worker: "A", session: "Gabriel", expected: "miss", title: "Triagem no APM",
    action: "Investigar no worker A",
    prefixState: "Contexto e pergunta inicial formam o prefixo.",
    result: "O worker A diagnosticou o alerta e gravou o KV do prefixo inicial.",
  },
  {
    id: "handoff", worker: "B", session: "Engenharia", expected: "redis", title: "Handoff para a engenharia",
    action: "Continuar no worker B",
    prefixState: "O mesmo prefixo acompanha o handoff para B.",
    result: "O worker B recuperou a chave original. Processou o diagnóstico de A, a evidência e a nova pergunta.",
  },
];
const outdatedMessage = "Reinicie a demo no terminal para carregar o novo roteiro.";
const sources = { miss: "Cache miss", redis: "Hit no Redis", stored: "KV gravado" };
const decimal = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 1 });
const number = (value) => Number.isFinite(value) ? decimal.format(value) : "—";
const timing = (value) => Number.isFinite(value) ? `${number(Math.round(value))} ms` : "—";
const bytes = (value) => {
  if (!Number.isFinite(value)) return "—";
  if (value < 1024) return `${number(value)} B`;
  return value >= 1048576 ? `${number(value / 1048576)} MiB` : `${number(value / 1024)} KiB`;
};

const state = { index: 0, busy: false, needsReset: true, current: null, history: [], scenario: null, protocolReady: null };
const currentStep = () => steps[state.index];
const isLast = () => state.index === steps.length - 1;

function notify(message, error = false) {
  const node = byId("run-status");
  node.textContent = message;
  node.dataset.error = error;
}

function badge(source, label = sources[source] || "Pronto") {
  const node = byId("cache-status");
  node.textContent = label;
  node.dataset.source = source;
}

async function endpoint(path, data) {
  const response = await fetch(path, data === undefined ? undefined : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  if (response.ok) return response;
  let reason;
  try {
    const payload = await response.json();
    reason = typeof payload.detail === "string" ? payload.detail : payload.message;
  } catch {
    reason = undefined;
  }
  throw new Error(reason || `O servidor respondeu HTTP ${response.status}.`);
}

async function status({ report = false } = {}) {
  const connection = byId("connection");
  try {
    const result = await (await endpoint("/api/status")).json();
    connection.dataset.state = result.redis_connected ? "online" : "offline";
    connection.title = result.redis_target || "Redis local";
    byId("connection-text").textContent = result.redis_connected ? "Redis conectado" : "Redis indisponível";
    if (result.model) {
      byId("runtime-label").textContent = `${result.model.split("/").pop()} · CPU · workers locais`;
    }
    if (Number.isInteger(result.prefix_tokens) && result.prefix_tokens > 0) {
      byId("prefix-size").textContent = `${number(result.prefix_tokens)} tokens`;
    }
    if (Array.isArray(result.context_sections)) showContext(result.context_sections);
    const scenario = result.scenario;
    state.protocolReady = ["triage_question", "handoff_question", "new_evidence"].every(
      (field) => typeof scenario?.[field] === "string" && scenario[field].trim().length > 0
    );
    if (!state.protocolReady) {
      notify(outdatedMessage, true);
      return false;
    }
    state.scenario = scenario;
    showScenario();
    if (report && !result.redis_connected) notify("Aguarde a conexão com o Redis para iniciar a demonstração.", true);
    return true;
  } catch {
    connection.dataset.state = "offline";
    byId("connection-text").textContent = "API indisponível";
    if (report) notify("Não foi possível consultar o servidor. Tente novamente.", true);
    return false;
  } finally {
    showControls();
  }
}

function showScenario() {
  const scenario = state.scenario;
  byId("triage-question").textContent = scenario?.triage_question || "Carregando o incidente…";
  byId("evidence-text").textContent = scenario?.new_evidence || "";
  byId("handoff-question").textContent = scenario?.handoff_question || "";
}

function showContext(sections) {
  if (sections.length !== 4 || sections.some((section) => typeof section?.label !== "string")) return;
  const pieces = sections.map(({ label, excerpt }) => {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = label;
    item.append(title);
    if (typeof excerpt === "string" && excerpt.trim()) {
      const sample = document.createElement("span");
      sample.textContent = excerpt.trim();
      sample.title = excerpt.trim();
      item.append(sample);
    }
    return item;
  });
  byId("context-sections").replaceChildren(...pieces);
}

function showRoute(run, phase) {
  const step = run?.step ?? currentStep();
  const workerName = step.worker;
  byId("route-session").textContent = `Sessão ${step.session}`;
  byId("route-worker").textContent = `Worker ${workerName}`;
  byId("route-process").textContent = run?.pid ? `CPU · PID ${run.pid}` : "Modelo local · CPU";
  const source = run?.measure.source;
  const hit = source === "redis";
  const hasRun = Boolean(phase || source);
  const lookup = phase === "lookup" || phase === "store";
  document.querySelector('[data-node="request"]').classList.toggle("active", hasRun);
  document.querySelector('[data-node="model"]').classList.toggle("active", hasRun && phase !== "request");
  document.querySelector('[data-node="cache"]').classList.toggle("active", lookup);
  document.querySelector('[data-node="cache"]').classList.toggle("hit", hit);
  document.querySelector('[data-link="request"]').classList.toggle("active", hasRun);
  document.querySelector('[data-link="cache"]').classList.toggle("active", lookup);
  document.querySelector('[data-link="cache"]').classList.toggle("hit", hit);
}

function showMetrics(run) {
  const measure = run?.measure ?? {};
  byId("ttft").textContent = timing(measure.ttft_ms);
  byId("prefill").textContent = number(measure.prefill_tokens);
  byId("reused").textContent = number(measure.cached_tokens);
  byId("bytes").textContent = bytes(measure.redis_bytes);
  document.querySelector(".metric-reuse").dataset.ready = measure.cached_tokens > 0;
  byId("reuse-note").textContent = Number.isFinite(measure.input_tokens)
    ? `de ${number(measure.input_tokens)} na entrada` : "prefixo recuperado";
  byId("redis-note").textContent = measure.redis_bytes > 0
    ? `${measure.source === "redis" ? "GET" : "SET"} · ${number(measure.redis_ms || 0)} ms`
    : "leitura ou escrita";
  const key = measure.key || "";
  byId("key-row").hidden = key.length === 0;
  const keyValue = byId("key-value");
  keyValue.textContent = key;
  keyValue.title = key;
  const out = measure.output_tokens ?? run?.outputCount ?? 0;
  byId("output-count").textContent = out ? `${number(out)} ${out === 1 ? "token" : "tokens"}` : "Sem geração";
}

function showControls() {
  const next = byId("next-button");
  const generate = byId("generate-button");
  const retry = state.current?.retryable;
  const done = state.current?.complete && !retry;
  generate.hidden = Boolean(done);
  byId("generate-label").textContent = retry ? "Tentar novamente" : currentStep().action;
  generate.disabled = state.busy || state.protocolReady === false;
  next.hidden = !done;
  next.disabled = state.busy || state.protocolReady === false;
  const resetAction = done && (!state.current.matched || isLast());
  const nextLabel = resetAction ? "Reiniciar" : steps[1].action;
  byId("next-label").textContent = nextLabel;
  byId("reset-button").disabled = state.busy || state.protocolReady === false;
}

function showJourney() {
  for (const [index, node] of stepNodes.entries()) {
    const finished = state.history[index];
    const active = state.index === index;
    const value = node.querySelector(".step-value");
    if (active) node.setAttribute("aria-current", "step");
    else node.removeAttribute("aria-current");
    node.dataset.state = finished ? (finished.matched ? "done" : "error")
      : active && state.busy ? "running" : active ? "ready" : "pending";
    value.textContent = finished ? timing(finished.measure.ttft_ms) : active ? "Atual" : "—";
  }
}

function loadStep() {
  const step = currentStep();
  state.current = null;
  byId("session-name").textContent = step.session;
  byId("session-worker").textContent = `Worker ${step.worker}`;
  byId("prefix-state").textContent = step.prefixState;
  showScenario();
  const handoff = step.id === "handoff";
  const previous = byId("previous-answer");
  previous.hidden = !handoff;
  previous.open = false;
  byId("previous-text").textContent = handoff ? state.history[0]?.answer ?? "" : "";
  byId("evidence-field").hidden = !handoff;
  byId("handoff-field").hidden = !handoff;
  output.replaceChildren();
  output.hidden = true;
  byId("output-empty").hidden = false;
  byId("output-empty").textContent = "Gere a resposta para acompanhar os tokens.";
  showMetrics();
  showRoute();
  badge("idle");
  showJourney();
  showControls();
  notify(step.id === "triage" ? "Pronto para investigar o alerta com o Gabriel." : "Preparando o handoff para a engenharia.");
}

function applyEvent(run, event) {
  if (event.type === "error") throw new Error(event.message || "A geração foi interrompida.");
  if (event.type === "stage") {
    run.phase = event.phase;
    if (Number.isFinite(event.pid)) run.pid = event.pid;
    if (event.outcome === "fallback") run.redisWarning = event.message;
    if (Number.isFinite(event.ttft_ms)) run.measure.ttft_ms = event.ttft_ms;
    if (Number.isFinite(event.redis_bytes)) {
      Object.assign(run.measure, { redis_bytes: event.redis_bytes, redis_ms: event.redis_ms });
    }
    showRoute(run, run.phase);
    showMetrics(run);
    if (event.phase === "decode") notify("Gerando com KV desta resposta.");
    else if (event.message) notify(event.message);
    return;
  }
  if (event.type === "cache" || event.type === "done") {
    Object.assign(run.measure, event);
    const stored = event.type === "done" && run.measure.source === "miss"
      && (run.measure.redis_write_bytes ?? run.measure.redis_bytes) > 0 && !run.redisWarning;
    badge(stored ? "stored" : run.measure.source);
    showMetrics(run);
    showRoute(run, run.phase);
    if (event.type === "done") run.complete = true;
    return;
  }
  if (event.type === "token") {
    if (!event.terminal) run.outputCount += 1;
    if (typeof event.text === "string" && event.text.length > 0) {
      run.answer += event.text;
      byId("output-empty").hidden = true;
      output.hidden = false;
      const span = document.createElement("span");
      span.className = "stream-token";
      span.textContent = event.text;
      output.append(span);
      responseSurface.scrollTop = responseSurface.scrollHeight;
    }
    byId("output-count").textContent = `${number(run.outputCount)} ${run.outputCount === 1 ? "token" : "tokens"}`;
  }
}

async function readEvents(response, handler) {
  if (!response.body) throw new Error("O navegador não recebeu o stream de geração.");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      buffer += decoder.decode(value, { stream: !done });
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) if (line.trim()) handler(JSON.parse(line));
      if (done) {
        if (buffer.trim()) handler(JSON.parse(buffer));
        return;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function cell(value, isNumber = false) {
  const td = document.createElement("td");
  td.textContent = value;
  if (isNumber) td.setAttribute("data-number", "");
  return td;
}

function showHistory() {
  const handoff = state.history[1];
  const comparison = byId("comparison");
  comparison.dataset.ready = Boolean(handoff?.matched);
  comparison.textContent = handoff?.matched
    ? `${number(handoff.measure.cached_tokens)} tokens de prefixo recuperados no worker B`
    : "Medido nesta execução";
  historyBody.replaceChildren();
  if (state.history.length === 0) {
    const row = document.createElement("tr");
    row.className = "empty-row";
    const description = cell("As execuções aparecem aqui depois de cada resposta.");
    description.colSpan = 6;
    row.append(description);
    historyBody.append(row);
    return;
  }
  for (const run of state.history) {
    const row = document.createElement("tr");
    row.dataset.selected = run === state.current;
    const stored = run.measure.source === "miss" && (run.measure.redis_write_bytes ?? run.measure.redis_bytes) > 0
      && !run.redisWarning;
    const operation = run.measure.source === "redis" ? "GET · hit"
      : stored ? "SET · Gravado" : sources[run.measure.source] || "—";
    const outcome = cell(operation);
    outcome.dataset.outcome = stored ? "stored" : run.measure.source;
    row.append(
      cell(run.step.title), cell(`${run.step.session} · ${run.step.worker}`), outcome,
      cell(number(run.measure.prefill_tokens), true),
      cell(number(run.measure.cached_tokens), true),
      cell(timing(run.measure.ttft_ms), true),
    );
    historyBody.append(row);
  }
}

async function generate() {
  if (state.busy || state.protocolReady === false || (state.current?.complete && !state.current?.retryable)) return;
  const step = currentStep();
  const run = { step, measure: {}, answer: "", outputCount: 0, phase: "request", complete: false };
  state.busy = true;
  state.current = run;
  output.replaceChildren();
  output.hidden = true;
  byId("output-empty").hidden = false;
  byId("output-empty").textContent = "Aguardando o primeiro token…";
  showControls();
  showJourney();
  showMetrics(run);
  showRoute(run, "request");
  badge("running", "Executando");
  notify(`Gerando no worker ${step.worker}…`);
  try {
    if (!state.scenario && !(await status())) {
      throw new Error(state.protocolReady === false ? outdatedMessage : "Não foi possível carregar o roteiro. Tente novamente.");
    }
    if (state.needsReset) {
      await endpoint("/api/reset", {});
      state.needsReset = false;
    }
    const options = { step: step.id, mode: "redis" };
    if (step.id === "handoff") options.previous_answer = state.history[0].answer;
    await readEvents(await endpoint("/api/generate", options), (event) => applyEvent(run, event));
    if (!run.complete) throw new Error("A resposta terminou sem métricas finais.");
    const hasData = step.expected === "miss" ? (run.measure.redis_write_bytes ?? run.measure.redis_bytes) > 0
      : run.measure.cached_tokens > 0;
    const originalKey = state.history[0]?.measure.key;
    const sameKey = Boolean(run.measure.key) && (step.id === "triage" || run.measure.key === originalKey);
    const hasAnswer = run.answer.trim().length > 0 && (step.id !== "triage" || [...run.answer].length <= 1200);
    run.matched = !run.redisWarning && run.measure.source === step.expected && hasData && sameKey && hasAnswer;
    run.retryable = Boolean(run.redisWarning);
    state.history[state.index] = run;
    const explanation = run.redisWarning
      ? `${run.redisWarning} Tente novamente após a reconexão.`
      : !hasAnswer
        ? "A resposta recebida não pode ser encaminhada. Reinicie para repetir a demonstração."
        : "O Redis retornou um caminho diferente do esperado. Reinicie para repetir a demonstração.";
    notify(run.matched ? step.result : explanation, !run.matched);
  } catch (error) {
    run.retryable = true;
    if (state.index === 0) state.needsReset = true;
    badge("error", "Falha na execução");
    notify(error.message, true);
  } finally {
    state.busy = false;
    showControls();
    showJourney();
    showHistory();
    await status();
  }
}

async function reset() {
  if (state.busy) return;
  state.busy = true;
  showControls();
  try {
    await endpoint("/api/reset", {});
    state.index = 0;
    state.needsReset = false;
    state.history = [];
    loadStep();
    showHistory();
    await status();
  } catch (error) {
    notify(error.message, true);
  } finally {
    state.busy = false;
    showControls();
  }
}

byId("generate-button").addEventListener("click", generate);
byId("reset-button").addEventListener("click", reset);
byId("next-button").addEventListener("click", () => {
  if (state.busy || state.protocolReady === false || !state.current?.complete) return;
  if (!state.current.matched || isLast()) {
    void reset();
    return;
  }
  state.index += 1;
  loadStep();
  showHistory();
  void generate();
});

byId("copy-key").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(byId("key-value").textContent);
    notify("Chave Redis copiada.");
  } catch {
    notify("Não foi possível acessar a área de transferência.", true);
  }
});
byId("architecture-button").addEventListener("click", () => byId("architecture-dialog").showModal());

loadStep();
status({ report: true });
