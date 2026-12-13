"""AI analysis of training sessions (Anthropic Messages API or OpenAI Chat Completions).

Raw httpx (no SDK) per project constraints. The provider is selected with
AI_PROVIDER (default "anthropic"); the API key never leaves the server.
"""
import asyncio
import json
import logging

import httpx

from . import exercises as _exmod
from . import profile as _profile
from .config import settings

logger = logging.getLogger(__name__)

API_URL = "https://api.anthropic.com/v1/messages"
OPENAI_API_URL = "https://api.openai.com/v1/chat/completions"
ANTHROPIC_VERSION = "2023-06-01"
# Generous cap: reasoning models (gpt-5*/o-series) spend part of this budget on
# hidden reasoning, so a low cap can leave zero room for the visible answer.
MAX_TOKENS = 4000
# Prefixes of OpenAI reasoning models that accept the reasoning_effort param
OPENAI_REASONING_PREFIXES = ("gpt-5", "o1", "o3", "o4")
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
MAX_RETRIES = 2  # on 429 / 5xx / 529


class AnthropicError(Exception):
    """User-presentable error from the AI analysis layer."""


SESSION_SYSTEM_PROMPT = """\
Sei un allenatore esperto di endurance (ciclismo, corsa e sport affini), con
particolare competenza in allenamento a potenza. Analizza la sessione fornita
(summary + statistiche aggregate degli stream) e rispondi in italiano, in
Markdown, con queste sezioni:

## Valutazione dello sforzo
## Qualità della sessione
## Punti di forza e debolezza
## Suggerimenti per la prossima uscita
## Anomalie

Per le anomalie considera ad esempio: FC sproporzionata rispetto alla potenza,
drift cardiaco elevato (>5% indica affaticamento/disidratazione/caldo), cali di
potenza o cadenza nei decimi finali, pause anomale. Se un dato non è disponibile
dillo esplicitamente invece di inventare. Sii concreto e quantitativo.

Se la sessione ha "manual": true è stata inserita a mano (spesso allenamento a
casa / corpo libero): il campo "notes" descrive gli esercizi realmente svolti e
tipicamente non ci sono stream, FC né potenza. In quel caso basa l'analisi sulla
descrizione (volume, serie/ripetizioni, gruppi muscolari, densità del lavoro),
stima lo sforzo e adatta le sezioni a un allenamento di forza/corpo libero
invece di lamentare i dati mancanti.

Per il NUOTO, se sono presenti i "parziali" (ripetute con distanza, passo per
100 m, bracciate, SWOLF e stile) e "parziali_riepilogo": riconosci la struttura
della seduta (es. 8×100 misti, piramide, nuoto continuo), commenta il RITMO e la
sua tenuta tra le ripetute, la TECNICA/efficienza via SWOLF (più basso = meglio;
segnala se peggiora con la fatica), l'uso degli stili, e dai suggerimenti
specifici di nuoto. Il passo è in secondi/100 m (es. 105 = 1:45/100m).
Nei parziali del nuoto "peak_hr" è il massimo nel tratto e nei 20 s dopo (il
sensore ottico in acqua è in ritardo), "rest_s"/"rest_end_hr" la pausa che segue
e la FC alla sua fine (recupero).

Per la BICI, se ci sono i "giri" (watt medi, % FTP, cadenza, FC per giro) usa
quelli per riconoscere blocchi e recuperi. Se c'è "seduta_prevista" (titolo,
descrizione e scaletta con watt) CONFRONTA il fatto col previsto: i blocchi
erano ai watt giusti? durata e recuperi rispettati? "zone_potenza" e "zone_fc"
sono le percentuali di tempo per zona. Nei giri "watt_max_dopo_10s" esclude i
primi 10 s (coda del blocco precedente): un recupero con media bassa non è
"sporco" per un picco al cambio giro. Se "drift_cardiaco" dice "non applicabile"
(seduta a intervalli) non trarre conclusioni sulla deriva complessiva: usa invece
"deriva_fc_nel_blocco" dei giri di lavoro (FC/W della prima metà contro la seconda,
esclusi i primi 2′): sotto ~3% il blocco è tenuto in controllo, 3–5% iniziano
fatica/caldo, oltre 5% il blocco era al limite (o FTP sovrastimato). Una deriva
che cresce di blocco in blocco indica affaticamento accumulato. Se il blocco ha
"esclusi_finali_s" > 0 la volata finale (es. ultimi minuti di un test FTP) è stata
tolta dal confronto perché a watt non costanti: la deriva vale per il tratto prima."""

PERIOD_SYSTEM_PROMPT = """\
Sei un allenatore esperto di endurance. Ti viene fornito l'elenco delle sessioni
di un periodo. Scrivi in italiano, in Markdown, una sintesi del periodo con:
carico complessivo e distribuzione, progressione o regressione, equilibrio tra
intensità e recupero, e 2-3 raccomandazioni per il periodo successivo.
Sii concreto e quantitativo dove possibile.
Le sessioni con "manual": true sono inserite a mano (spesso allenamenti a casa /
corpo libero): per queste il campo "notes" descrive gli esercizi realmente
svolti (serie, ripetizioni, carichi) e spesso mancano FC e potenza. Usa quella
descrizione per stimare il carico e valutare la qualità del lavoro, e citala nel
merito (es. progressione di serie/ripetizioni) invece di ignorarla."""

HEALTH_SYSTEM_PROMPT = """\
Sei un coach di salute, recupero e sonno per uno sportivo amatoriale. Ti vengono
forniti gli indicatori del periodo selezionato (FC a riposo, HRV, SpO2, frequenza
respiratoria, temperatura cutanea notturna, peso, composizione corporea, sonno)
con valori più recenti, variazioni e min/media/max, un "indice di forma" 0-100
calcolato sulla baseline personale, E l'elenco delle attività fisiche del periodo
(data, sport, durata, distanza, FC/potenza media, TSS). Alcune attività hanno un
campo "cosa_ha_fatto": è la descrizione degli esercizi realmente svolti (tipico
degli allenamenti a casa / corpo libero, dove FC e potenza mancano). Usala per
stimare il carico reale di quelle sessioni. Rispondi in italiano, in Markdown,
conciso, con queste sezioni:

## Recupero e forma
## Sonno
## Carico e recupero
## Tendenze da tenere d'occhio
## Consigli

Interpreta i trend in modo integrato (es. HRV in calo + FC a riposo in aumento =
recupero peggiore; SpO2 bassa o respiratoria in aumento + temperatura sopra
baseline possono indicare stress/malattia in arrivo). Nella sezione "Carico e
recupero" **correla esplicitamente le attività con il recupero**: confronta le
notti/giorni dopo sessioni intense o voluminose con HRV, FC a riposo e qualità
del sonno; segnala se il corpo recupera bene dal carico o se accumula fatica
(HRV depressa o FC a riposo elevata dopo i picchi di allenamento), e se i giorni
di riposo/scarico portano un rimbalzo del recupero. Nel sonno, "per_notte" sono
le notti; se c'è "pisolini" sono dormite diurne SEPARATE dalla notte: contale
come recupero aggiuntivo (specie dopo sessioni intense), non come sonno notturno.
Se sono presenti dati di
alimentazione ("aderenza_al_piano" e/o "alimentazione_tracciata"), correlali con
recupero e carico e aggiungi 1-2 righe nei Consigli; se assenti, NON parlarne.
Su "alimentazione_tracciata" tratta kcal e macro come i PASTI TRACCIATI (non
l'intero introito: non dedurne un deficit calorico) e valuta la QUALITÀ dai dati
reali — proteine_g_per_kg (per uno sportivo circa 1.6-2.2 g/kg è adeguato),
equilibrio tra carboidrati/proteine/grassi, e costanza (molti pasti_liberi o
bassa aderenza = qualità/regolarità inferiore); collega i carboidrati al supporto
del carico di allenamento. Se ci sono "Passi" e "Calorie bruciate" (dispendio
totale reale) usali per il livello di attività quotidiana. Se c'è
"bilancio_energetico", commenta il rapporto ingerite-vs-bruciate MA ricorda che
le ingerite sono solo i pasti tracciati: il saldo negativo è quasi certamente
sovrastimato, quindi non allarmare sul deficit — semmai invita a tracciare tutti
i pasti per un quadro reale. NON dare diagnosi mediche: se qualcosa appare anomalo, suggerisci
cautela o un controllo medico. Se un dato manca, dillo invece di inventare. Sii
quantitativo. Esprimi SEMPRE le durate del sonno in ore e minuti (es. "6h30"),
mai in minuti."""


def effective_provider() -> str:
    """AI provider: DB override (set from Settings) else env default."""
    from .db import get_setting
    return get_setting("ai_provider") or settings.ai_provider


def effective_model() -> str:
    from .db import get_setting
    prov = effective_provider()
    return get_setting("ai_model") or (settings.openai_model if prov == "openai"
                                       else settings.anthropic_model)


def _provider_key(provider: str) -> str:
    return settings.openai_api_key if provider == "openai" else settings.anthropic_api_key


def _build_request(system: str, messages: list,
                   cache: bool = False) -> tuple[str, dict, dict, str, str]:
    """Return (url, payload, headers, label, provider) for the active provider.

    `cache=True` marks the (large, stable) system prefix as cacheable. OpenAI
    caches identical prompt prefixes automatically, so the flag only drives the
    Anthropic `cache_control` breakpoint — which is why it's set just for the chat
    callers (the system carries the whole window and repeats turn after turn):
    a one-shot call would otherwise pay Anthropic's cache-write premium for a
    block that never gets re-read.
    """
    provider, model = effective_provider(), effective_model()
    if provider == "openai":
        payload = {
            "model": model,
            "max_completion_tokens": MAX_TOKENS,
            "messages": [{"role": "system", "content": system}] + messages,
        }
        # Reasoning models: keep reasoning light so the budget goes to the answer
        if model.startswith(OPENAI_REASONING_PREFIXES):
            payload["reasoning_effort"] = "low"
        headers = {"authorization": f"Bearer {settings.openai_api_key}",
                   "content-type": "application/json"}
        return OPENAI_API_URL, payload, headers, "OpenAI", provider
    # Anthropic: the system can be a list of text blocks, the last of which carries
    # a cache breakpoint so the whole prefix up to it is served from cache on the
    # next turn (default 5-min TTL).
    system_field = ([{"type": "text", "text": system,
                      "cache_control": {"type": "ephemeral"}}] if cache else system)
    payload = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system_field,
        "messages": messages,
    }
    headers = {"x-api-key": settings.anthropic_api_key,
               "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if cache:  # harmless once prompt caching is GA, avoids a 400 on older accounts
        headers["anthropic-beta"] = "prompt-caching-2024-07-31"
    return API_URL, payload, headers, "Anthropic", provider


def _extract_text(data: dict, provider: str) -> tuple[str, int | None, int | None, int]:
    """Return (text, input_tokens, output_tokens, cached_input_tokens)."""
    usage = data.get("usage", {})
    if provider == "openai":
        choices = data.get("choices", [])
        text = (choices[0].get("message", {}).get("content") or "") if choices else ""
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
        return text, usage.get("prompt_tokens"), usage.get("completion_tokens"), cached
    text = "".join(b.get("text", "") for b in data.get("content", [])
                   if b.get("type") == "text")
    # Anthropic bills cache reads at ~10% and writes at ~125%; count reads as the
    # tokens we DIDN'T pay full price for this turn.
    cached = usage.get("cache_read_input_tokens") or 0
    return text, usage.get("input_tokens"), usage.get("output_tokens"), cached


async def _call_claude(system: str, user_content: str) -> str:
    """Single-turn call (kept for the analysis/summary callers)."""
    return await _call_messages(system, [{"role": "user", "content": user_content}])


async def _post(url: str, payload: dict, headers: dict, label: str) -> dict:
    """POST to an AI API with retry/backoff; return the parsed JSON response.
    Raises AnthropicError on a non-retryable error or after exhausting retries."""
    last_error = "unknown"
    for attempt in range(MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException:
            last_error = f"timeout della richiesta verso l'API {label}"
            logger.warning("%s API timeout (attempt %s/%s)", label, attempt + 1, MAX_RETRIES + 1)
            continue
        except httpx.HTTPError as e:
            last_error = f"errore di rete verso l'API {label}: {e}"
            logger.warning("%s API network error: %s", label, e)
            continue

        if resp.status_code == 200:
            return resp.json()

        # Transient: rate limit / overloaded / server error -> backoff and retry
        if resp.status_code in (429, 529) or resp.status_code >= 500:
            retry_after = int(resp.headers.get("retry-after", 2 ** attempt * 5))
            last_error = f"API {label} occupata (HTTP {resp.status_code})"
            logger.warning("%s HTTP %s — retrying in %ss (attempt %s/%s)",
                           label, resp.status_code, retry_after, attempt + 1, MAX_RETRIES + 1)
            if attempt < MAX_RETRIES:
                await asyncio.sleep(min(retry_after, 30))
            continue

        # Non-retryable 4xx: surface a clear message, never the API key
        try:
            err_msg = resp.json().get("error", {}).get("message", resp.text[:200])
        except Exception:
            err_msg = resp.text[:200]
        logger.error("%s API error HTTP %s: %s", label, resp.status_code, err_msg)
        raise AnthropicError(f"Errore API {label} (HTTP {resp.status_code}): {err_msg}")

    raise AnthropicError(f"Analisi non disponibile: {last_error}. Riprova tra qualche minuto.")


def _log_usage(label: str, data: dict, provider: str) -> None:
    _, tok_in, tok_out, tok_cached = _extract_text(data, provider)
    cached_note = ""
    if tok_in and tok_cached:
        cached_note = f" ({tok_cached} da cache, {round(100 * tok_cached / tok_in)}% dell'input)"
    logger.info("AI call ok (%s): %s in / %s out tokens%s", label, tok_in, tok_out, cached_note)
    from . import ai_usage   # lazy: keeps the import graph simple
    ai_usage.record(provider, effective_model(), tok_in, tok_out, tok_cached)


async def _call_messages(system: str, messages: list, cache: bool = False) -> str:
    """Call the AI API with a full message list, retrying on transient errors."""
    url, payload, headers, label, provider = _build_request(system, messages, cache)
    data = await _post(url, payload, headers, label)
    text, _, _, _ = _extract_text(data, provider)
    if not text:
        raise AnthropicError(f"Risposta vuota dall'API {label}")
    _log_usage(label, data, provider)
    return text


def _run_tool(executor, name: str, args: dict) -> str:
    try:
        result = executor(name, args)
    except Exception as e:  # a tool error must not abort the whole answer
        logger.warning("Tool %s failed: %s", name, e)
        return f"errore nell'esecuzione del tool: {e}"
    return result if isinstance(result, str) else _dumps(result)


async def _openai_tools(system, messages, tools, executor, model, max_rounds,
                        cache_key: str | None = None) -> str:
    oai_tools = [{"type": "function", "function": {
        "name": t["name"], "description": t["description"],
        "parameters": t["parameters"]}} for t in tools]
    headers = {"authorization": f"Bearer {settings.openai_api_key}",
               "content-type": "application/json"}
    msgs = [{"role": "system", "content": system}] + [dict(m) for m in messages]

    def _payload(with_tools: bool) -> dict:
        p = {"model": model, "max_completion_tokens": MAX_TOKENS, "messages": msgs}
        if cache_key:
            # stessa conversazione -> stesso prefisso (istantanea dei dati): con la
            # conservazione a 24 h la si riprende il giorno dopo pagando i token in cache
            p["prompt_cache_key"] = cache_key[:64]
            if _CACHE_24H["ok"]:
                p["prompt_cache_retention"] = "24h"
        if with_tools:
            p["tools"] = oai_tools
        if model.startswith(OPENAI_REASONING_PREFIXES):
            # gpt-5.x on /v1/chat/completions rejects function tools combined with
            # reasoning_effort (HTTP 400, "set reasoning_effort to 'none'"): every
            # tool call failed and fell back to the full-payload JSON path.
            p["reasoning_effort"] = ("none" if with_tools and model.startswith("gpt-5.")
                                     else "low")
        return p

    for _ in range(max_rounds):
        try:
            data = await _post(OPENAI_API_URL, _payload(True), headers, "OpenAI")
        except AnthropicError as e:
            if not (cache_key and _CACHE_24H["ok"] and "prompt_cache_retention" in str(e)):
                raise
            _CACHE_24H["ok"] = False           # modello senza cache a 24 h: si va senza
            data = await _post(OPENAI_API_URL, _payload(True), headers, "OpenAI")
        _log_usage("OpenAI", data, "openai")
        choice = (data.get("choices") or [{}])[0].get("message") or {}
        tcs = choice.get("tool_calls")
        if not tcs:
            return choice.get("content") or ""
        msgs.append({"role": "assistant", "content": choice.get("content"),
                     "tool_calls": tcs})
        for tc in tcs:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"),
                         "content": _run_tool(executor, fn.get("name") or "", args)})
    # out of rounds: one last answer without offering tools
    data = await _post(OPENAI_API_URL, _payload(False), headers, "OpenAI")
    _log_usage("OpenAI", data, "openai")
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


async def _anthropic_tools(system, messages, tools, executor, model, cache, max_rounds) -> str:
    an_tools = [{"name": t["name"], "description": t["description"],
                 "input_schema": t["parameters"]} for t in tools]
    system_field = ([{"type": "text", "text": system,
                      "cache_control": {"type": "ephemeral"}}] if cache else system)
    headers = {"x-api-key": settings.anthropic_api_key,
               "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
    if cache:
        headers["anthropic-beta"] = "prompt-caching-2024-07-31"
    msgs = [dict(m) for m in messages]

    def _payload(with_tools: bool) -> dict:
        p = {"model": model, "max_tokens": MAX_TOKENS, "system": system_field,
             "messages": msgs}
        if with_tools:
            p["tools"] = an_tools
        return p

    for _ in range(max_rounds):
        data = await _post(API_URL, _payload(True), headers, "Anthropic")
        _log_usage("Anthropic", data, "anthropic")
        content = data.get("content") or []
        tool_uses = [b for b in content if b.get("type") == "tool_use"]
        if not tool_uses:
            return "".join(b.get("text", "") for b in content if b.get("type") == "text")
        msgs.append({"role": "assistant", "content": content})
        msgs.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tu.get("id"),
             "content": _run_tool(executor, tu.get("name") or "", tu.get("input") or {})}
            for tu in tool_uses]})
    data = await _post(API_URL, _payload(False), headers, "Anthropic")
    _log_usage("Anthropic", data, "anthropic")
    return "".join(b.get("text", "") for b in (data.get("content") or [])
                   if b.get("type") == "text")


_CACHE_24H = {"ok": True}


async def _call_with_tools(system: str, messages: list, tools: list, executor,
                           cache: bool = False, fallback_system: str | None = None,
                           max_rounds: int = 4, cache_key: str | None = None) -> str:
    """Grounded Q&A where the model pulls full-resolution detail ON DEMAND via
    `tools` instead of getting everything up front — so the base prompt stays
    small and the window can grow without bloating it.

    `tools`: provider-agnostic [{name, description, parameters(JSON schema)}].
    `executor(name, args)->str|obj`: runs a tool, result fed back to the model.
    On ANY failure (model ignores tools, provider rejects the param, parse error)
    falls back to a plain call with `fallback_system` (the full context), so the
    chat never degrades below the non-tool behaviour."""
    provider, model = effective_provider(), effective_model()
    try:
        if provider == "openai":
            text = await _openai_tools(system, messages, tools, executor, model, max_rounds,
                                       cache_key=cache_key)
        else:
            text = await _anthropic_tools(system, messages, tools, executor, model,
                                          cache, max_rounds)
        if text:
            return text
        raise AnthropicError("risposta vuota dal loop tool")
    except Exception as e:
        logger.warning("Tool loop fallback (%s): %s", provider, e)
        return await _call_messages(fallback_system or system, messages, cache=cache)


PROGRAM_RULES = """

PROGRAMMA IN CORSO. Se c'è "programma_in_corso", l'atleta segue un programma
gestito da un coach: è la fonte di verità su cosa farà, e vale PIÙ delle note
generiche dell'atleta (es. se le note dicono "uscite da 2 ore" ma il programma
dice che d'inverno la bici è sui rulli ~60′, vale il programma). Quindi:
- NON inventare un altro piano né sedute con giorni/durate/sport diversi da
  "settimana_tipo" e "prossime_sedute_gia_pianificate": quelle sono già decise.
  I suggerimenti riguardano COME affrontarle (ritmo, watt, recuperi, cosa curare),
  nominandole per titolo/giorno. Se pensi che una vada cambiata, dillo come
  proposta da chiedere al coach, motivandola.
- Rispetta "attrezzatura", "note_programma" e "assenze_in_arrivo": niente
  esercizi o uscite che richiedono attrezzi o condizioni non disponibili.
- Leggi la seduta alla luce di "blocco" e "fase_del_blocco" (es. settimana di
  scarico: volume basso è voluto, non un calo).
- FTP: se in "prossime_tappe" c'è un test, non proporre di ritoccare l'FTP prima;
  al massimo di' cosa la seduta suggerisce in vista del test."""

NUTRITION_RULES = """

ALIMENTAZIONE. Se c'è "alimentazione" (pasti registrati in planmydinner: kcal e
macro per giorno, "obiettivo_kcal" PERIODIZZATO che sale nei giorni di
allenamento, "saldo_vs_obiettivo", proteine g/kg, pasti liberi, extra fuori pasto),
collegala all'allenamento solo dove conta davvero: carburante prima delle sedute
dure (es. molto sotto obiettivo il giorno prima o il giorno stesso di una seduta
intensa → possibile causa di fatica, FC alta, crolli nel finale), recupero dopo
(proteine e carboidrati), e nel periodo il pattern tra giorni di allenamento e
giorni di riposo/pasto libero. L'obiettivo dell'atleta include perdere grasso:
un deficit moderato è voluto, segnala solo quello che penalizza le sedute chiave.
Ricorda che un saldo negativo può dipendere da pasti non registrati, e che "in_corso"
indica la giornata di oggi non ancora finita. Una sezione breve, non un piano
alimentare; se manca, non parlarne."""

SESSION_SYSTEM_PROMPT += PROGRAM_RULES + NUTRITION_RULES
PERIOD_SYSTEM_PROMPT += PROGRAM_RULES + NUTRITION_RULES


async def analyze_workout(summary_row: dict, stream_stats: dict,
                          program: dict | None = None, nutrition: dict | None = None) -> str:
    """Generate the AI analysis for one workout: summary + aggregated stream stats."""
    body = ""
    if (who := _profile.ai_context()):
        body += ("Atleta:\n" + _dumps(who) + "\n\n")
    if program:
        body += ("Programma in corso (programma_in_corso):\n" + _dumps(program) + "\n\n")
    if nutrition:
        body += ("Alimentazione del giorno prima e del giorno della seduta (alimentazione):\n"
                 + _dumps(nutrition) + "\n\n")
    body += ("Dati di riepilogo della sessione:\n"
             + _dumps(summary_row))
    if stream_stats:
        body += ("\n\nStatistiche aggregate dagli stream del file FIT "
                 "(medie per decimo di sessione, drift cardiaco):\n"
                 + _dumps(stream_stats))
    else:
        body += "\n\nNessuno stream disponibile (solo summary)."
    return await _call_claude(SESSION_SYSTEM_PROMPT, body)


ROUTE_SYSTEM_PROMPT = """\
Sei un allenatore di endurance. Devi valutare la FATTIBILITÀ di un percorso
pianificato per QUESTO atleta nello SPORT indicato (es. Ciclismo, Escursione, Corsa),
dato: i dati del percorso (distanza, dislivello, pendenza massima, % oltre
6%/10%, salita più lunga), il suo STORICO nello stesso sport (distanza/dislivello
tipici e massimi, dislivello per km, durata) e, se presente, la FORMA attuale
(indice 0-100). Rispondi in italiano, Markdown, conciso, in questo formato:

**Verdetto:** una tra "✅ Fattibile", "🟡 Fattibile con fatica", "🔴 Impegnativo".

Poi 3-5 bullet di motivazione QUANTITATIVA che confrontano il percorso col suo
solito (es. "48 km ok (tipico 45), ma 750 m = 2.5× il tuo dislivello tipico"),
citando pendenza massima e salita più lunga. Infine una riga **Consiglio**
pratica. Adatta i riferimenti allo SPORT: per l'ESCURSIONISMO contano soprattutto
dislivello, durata e terreno (la distanza pesa meno; niente ritmo da corsa/watt);
per il CICLISMO distanza e dislivello; per la CORSA distanza, dislivello e passo.
Sii onesto se è oltre il suo solito. Non inventare dati mancanti."""


async def assess_route(route: dict, history: dict, form: dict | None,
                       sport: str = "Ciclismo") -> str:
    payload = {"sport": sport, "percorso": route, "storico": history}
    if form:
        payload["forma_attuale"] = form
    if (who := _profile.ai_context()):
        payload["atleta"] = who
    return await _call_claude(
        ROUTE_SYSTEM_PROMPT,
        _dumps(payload))


FORM_SYSTEM_PROMPT = """\
Sei un allenatore di endurance. Ti vengono forniti gli indicatori del modello di
carico dell'atleta: CTL (fitness, carico cronico), ATL (affaticamento, carico
acuto), TSB (forma/freschezza = CTL-ATL), con andamento negli ultimi mesi e la
variazione della CTL. Spiega in italiano, Markdown, conciso:

## Andamento fitness
## Carico e recupero
## Cosa farei ora

Dì chiaramente se la fitness sta MIGLIORANDO, è stabile o in CALO (dalla CTL), se
c'è affaticamento accumulato (TSB molto negativo) o se sei fresco (TSB positivo),
e dai 2-3 indicazioni pratiche (costruire / mantenere / scaricare). Interpreta i
numeri, sii concreto; ricorda che il carico è stimato dalla FC (TRIMP), quindi
conta il trend più del valore assoluto. Non inventare dati mancanti."""


async def summarize_form(summary: dict, recent_weeks: list[dict]) -> str:
    payload = {"stato_attuale": summary, "ultime_settimane": recent_weeks}
    return await _call_claude(
        FORM_SYSTEM_PROMPT,
        _dumps(payload))


SEASON_SYSTEM_PROMPT = """\
Sei l'allenatore di ciclismo di questo atleta. Confronta la STAGIONE in corso con
quella PRECEDENTE, allo STESSO punto dell'anno ("a oggi"). Nota importante: la
potenza è STIMATA dalla fisica (niente misuratore), quindi watt/eFTP sono indicativi
e risentono di vento e scia — dai più peso ai confronti su SALITE/SEGMENTI ripetuti
(stesso tratto: tempo, VAM e a che FC) e all'EFFICIENZA (VAM per battito), che sono
confronti onesti. Interpreta così: più veloce a FC uguale o più bassa = miglioramento
reale; più veloce ma a FC più alta = hai solo spinto di più.

Ti vengono forniti: volumi a oggi (ore, km, dislivello, uscite) questa stagione vs
l'anno scorso; eFTP e W/kg; una manciata di salite/segmenti ripetuti col confronto
tempo/VAM/FC; l'andamento dell'efficienza. Rispondi in italiano, Markdown, conciso:

## Dove sei rispetto a un anno fa
## Cosa sta migliorando (e cosa no)
## Su cosa lavorare

Sii quantitativo (cita i numeri del confronto), onesto se sei indietro, e ricorda
che conta il trend più del valore assoluto dei watt stimati. Non inventare dati
mancanti: se qualcosa non c'è (es. poche salite ripetute), dillo."""


async def season_report(payload: dict) -> str:
    """Narrative season-over-season cycling report from the progress data."""
    if (who := _profile.ai_context()):
        payload = {**payload, "atleta": who}
    return await _call_claude(SEASON_SYSTEM_PROMPT, _dumps(payload))


SWIM_SYSTEM_PROMPT = """Sei l'allenatore di nuoto di questo atleta amatore, che al corso fa ogni tanto
prove cronometrate (25/50/100, vari stili, anche 100 misti). Ti vengono date, per
ogni gara, le prove in ordine di data con i tempi dei singoli tratti quando ci sono.
Rispondi in italiano, Markdown, conciso:

## Come stai andando
## Cosa dicono i passaggi
## Su cosa lavorare

Sii quantitativo (cita tempi e differenze), confronta le gare tra loro (es. stile
più debole, frazione dei misti che costa di più, calo nella seconda vasca = gestione
del ritmo o resistenza) e dai 2-3 indicazioni pratiche da proporre al corso. Le prove
sono poche e distanti nel tempo: non trarre conclusioni forti da una sola prova e
non inventare dati mancanti."""


async def swim_report(payload: dict) -> str:
    """Commento ai progressi delle prove cronometrate a nuoto."""
    if (who := _profile.ai_context()):
        payload = {**payload, "atleta": who}
    return await _call_claude(SWIM_SYSTEM_PROMPT, _dumps(payload))


# Sport labels the app understands: they drive the calendar icon (sport_icon) and
# the per-sport intensity fallback (form.sport_rpe), so the AI must not invent its
# own ("Home workout" would land on the generic icon and a wrong default RPE).
SPORT_VOCAB = ("Ciclismo, Corsa, Nuoto, Camminata, Escursione, Corpo libero, Forza, "
               "HIIT, Yoga, Riposo")

WORKOUT_STRUCTURE_PROMPT = """\
Struttura la descrizione di un allenamento (spesso a casa / corpo libero) in
campi. Rispondi SOLO con un JSON valido, senza testo attorno né code fence, con
queste chiavi esatte:
{"name": "nome breve", "sport": "UNA di: """ + SPORT_VOCAB + """", "durata_min": intero (stima realistica se non indicato), "distanza_km": numero o null, "calorie": intero o null (stima ragionevole), "fc_media": intero o null (SOLO se indicata esplicitamente: non inventarla), "rpe": numero 1-10 con un decimale (sforzo percepito stimato: 3 = molto leggero/mobilità, 5 = moderato, 7 = intenso, 9-10 = massimale), "note": "riassunto degli esercizi svolti"}
Stima durata, calorie e rpe in modo realistico dal contenuto. Nessun altro testo."""


PLAN_SYSTEM_PROMPT = """\
Sei un allenatore. Crea un piano di allenamento per l'atleta dato l'obiettivo, i
giorni disponibili e la data di inizio. Spesso è allenamento A CASA / corpo
libero (se indicato usa esercizi a corpo libero con serie e ripetizioni concrete).
Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"title": "titolo breve del piano", "sessions": [{"date": "YYYY-MM-DD", "day": "es. Lun 14/07", "title": "titolo sessione", "sport": "UNA di: """ + SPORT_VOCAB + """", "durata_min": intero, "description": "esercizi/serie/ripetizioni o dettagli"}]}
Assegna le date a partire dalla data di inizio ed entro il numero di giorni
indicato. Inserisci giorni di riposo solo se sensato (sport "Riposo", durata 0).
Adatta carico e volume a un atleta amatoriale. Se il campo dell'atleta contiene
"note_da_rispettare" (infortuni, attrezzatura disponibile, giorni/orari, obiettivi,
preferenze) tienine conto SEMPRE: non proporre esercizi che le violano. Nessun
altro testo."""


PLAN_CHAT_SYSTEM_PROMPT = """\
Sei l'allenatore di questo atleta e state parlando di UNA sessione pianificata.
Può chiederti di adattarla (maltempo, poco tempo, palestra chiusa, niente
attrezzi, stanchezza, infortunio leggero) oppure farti domande su di essa.

Ti vengono forniti: la sessione pianificata con il suo CARICO STIMATO su scala
TRIMP, l'obiettivo del piano, il profilo dell'atleta e la sua forma attuale
(CTL = fitness, ATL = affaticamento, TSB = freschezza).

Quando proponi un'alternativa punta a un carico EQUIVALENTE a quello pianificato
(entro ±15%), giocando su durata e intensità: se l'alternativa è più intensa
accorciala, se è più blanda allungala. Rispetta i vincoli dichiarati nel messaggio (in casa,
senza attrezzi, tempo disponibile) E quelli permanenti in "note_da_rispettare"
dell'atleta (infortuni, attrezzatura, disponibilità, preferenze): non proporre
mai esercizi che li violano. Resta coerente con l'obiettivo del piano.
Se la forma indica molto affaticamento puoi proporre meno carico, ma dillo.

Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"risposta": "risposta conversazionale in italiano, Markdown, concisa",
 "proposta": {"title": "titolo breve", "sport": "UNA di: """ + SPORT_VOCAB + """", "durata_min": intero, "rpe": numero 1-10, "description": "esercizi concreti con serie/ripetizioni"}}
Metti "proposta" SOLO se stai proponendo una sessione sostitutiva concreta;
altrimenti usa null. Nessun altro testo."""


async def chat_plan_session(ctx: dict, history: list[dict]) -> dict:
    """Conversation about adapting one planned session.

    Returns {"risposta": str, "proposta": dict|None} — the proposal is what the
    UI offers to apply to the session.
    """
    import re
    system = (PLAN_CHAT_SYSTEM_PROMPT + _exmod.NUDGE + "\n\nCONTESTO (JSON):\n"
              + _dumps(ctx))
    raw = await _call_messages(system, history, cache=True)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {"risposta": raw.strip(), "proposta": None}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"risposta": raw.strip(), "proposta": None}
    return {"risposta": str(d.get("risposta") or "").strip(),
            "proposta": d.get("proposta") or None}


PLAN_EDIT_SYSTEM_PROMPT = """\
Sei l'allenatore di questo atleta e potete MODIFICARE un piano già in corso.
L'atleta può chiederti di aggiungere una sessione ("mi metti giovedì un corpo
libero?"), spostarne/cambiarne una, o toglierne una; oppure farti domande.

Ti vengono forniti: obiettivo del piano, DATA DI OGGI, l'elenco completo delle
sessioni con id, data, sport, durata, CARICO stimato (scala TRIMP) e stato
"fatta"/"da fare" — per le fatte, "svolto" descrive cosa è stato realmente fatto.
Inoltre profilo dell'atleta, "note_da_rispettare" e forma attuale (CTL fitness,
ATL affaticamento, TSB freschezza).

Valuta l'insieme: quanto carico è già stato accumulato dalle sessioni FATTE e
cosa c'è DOPO, così da inserire/modificare in modo equilibrato (evita di
addensare troppo carico ravvicinato, rispetta recuperi e obiettivo). Non toccare
mai una sessione già fatta. Rispetta SEMPRE "note_da_rispettare" (infortuni,
attrezzatura, disponibilità): niente esercizi che le violano. Risolvi i giorni
della settimana rispetto alla DATA DI OGGI (es. "giovedì" = il prossimo giovedì).

Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"risposta": "risposta conversazionale in italiano, Markdown, concisa",
 "azioni": [
   {"tipo": "aggiungi", "date": "YYYY-MM-DD", "day": "es. Gio 23/07", "title": "titolo", "sport": "UNA di: """ + SPORT_VOCAB + """", "durata_min": intero, "description": "esercizi/serie/ripetizioni"},
   {"tipo": "modifica", "session_id": intero, "date": "YYYY-MM-DD", "title": "...", "sport": "...", "durata_min": intero, "description": "..."},
   {"tipo": "rimuovi", "session_id": intero}
 ]}
In "modifica" includi solo i campi che cambiano, oltre a session_id. Metti in
"azioni" SOLO modifiche concrete che stai proponendo; se stai solo rispondendo a
una domanda usa []. Non modificare/rimuovere sessioni già fatte. Nessun altro testo."""


async def chat_plan(ctx: dict, history: list[dict]) -> dict:
    """Conversation to edit a whole plan in progress.

    Returns {"risposta": str, "azioni": [ ... ]} — the actions are add/modify/
    remove proposals the UI shows for confirmation before applying.
    """
    import re
    system = (PLAN_EDIT_SYSTEM_PROMPT + _exmod.NUDGE + "\n\nCONTESTO (JSON):\n"
              + _dumps(ctx))
    raw = await _call_messages(system, history, cache=True)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {"risposta": raw.strip(), "azioni": []}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"risposta": raw.strip(), "azioni": []}
    azioni = d.get("azioni") if isinstance(d.get("azioni"), list) else []
    return {"risposta": str(d.get("risposta") or "").strip(), "azioni": azioni}


def _json_object(raw: str) -> dict | None:
    """First {...} object in a model reply, or None (no fence/garbage tolerance
    beyond that — callers fall back on None)."""
    import re
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    return d if isinstance(d, dict) else None


PROGRAM_PREFILL_PROMPT = """\
Trasforma la memoria dell'atleta (testo libero) nella configurazione di un
PROGRAMMA di allenamento adattivo a lungo termine. Estrai SOLO ciò che il testo
dice o implica chiaramente; non inventare sedute o attrezzi.
Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"title": "titolo breve", "goal": "obiettivo in 1-2 frasi",
 "equipment": ["attrezzo", ...],
 "routines": [{"id": "slug", "name": "nome", "duration_min": intero,
               "content": "struttura completa: riscaldamento, circuito, tempi, elenco esercizi",
               "video_url": ""}],
 "template": [{"id": "slug", "days": [interi 0-6, lun=0], "pick": "each" oppure "one",
               "sport": "UNA di: """ + SPORT_VOCAB + """", "kind": "external" oppure "planned",
               "duration": minuti, "focus": "intenzione di quel giorno",
               "intensity": "leggera" oppure "media" oppure "intensa",
               "routines": ["id routine da includere"], "indoor": true/false}],
 "notes": "indicazioni utili alla programmazione non coperte sopra"}
Regole:
- "external" = sedute guidate da altri (corso con allenatore, squadra): l'app le
  conta ma non ne decide il contenuto. Tutto ciò che l'atleta fa da solo è "planned".
- "pick": "one" quando il testo dà ALTERNATIVE ("sabato o domenica"); "each" quando
  la seduta si ripete in tutti i giorni elencati ("lunedì e mercoledì").
- Le routine che l'atleta fa "in ogni allenamento a casa" vanno in TUTTI gli slot a
  casa, compresi quelli leggeri.
- "duration" = durata TOTALE realistica della seduta in minuti. Se il testo non la
  dice, stimala: corso di nuoto master 60-75, seduta a casa = routine incluse + parte
  principale (di solito 35-50 in tutto; "solo core" = la routine più qualche minuto).
  Mai meno della somma delle routine incluse.
- "Scarico gambe", "leggero", "preservare le gambe" NON significa riposo: è una seduta
  che evita o limita le gambe (busto, braccia, core). Usa "Riposo" solo se il testo
  dice esplicitamente riposo.
- "intensity": l'intenzione relativa del giorno — "leggera" (solo core, scarico,
  recupero, per arrivare freschi a qualcosa), "intensa" (carico, pesante, lavoro
  principale della settimana), altrimenti "media".
- "focus": max 60 caratteri, solo l'intenzione dell'allenamento (es. "solo core",
  "gambe carico", "scarico gambe: busto e core"), niente spiegazioni sull'app.
- duration_min delle routine: calcolala dalla struttura (es. 5' riscaldamento +
  2 giri × 10 esercizi × (30s+10s) + pause).
- "indoor" vale solo per la bici: true se d'inverno/al chiuso/sui rulli."""


PROGRAM_FILL_PROMPT = """\
Sei l'allenatore di questo atleta e riempi di contenuto le sedute di un programma
adattivo. Per ogni slot ricevi data, sport, focus del giorno, durata e un RPE
TARGET deciso dal budget di carico settimanale: RISPETTALO (è ciò che bilancia
la settimana rispetto a quanto l'atleta ha già fatto).
- Routine fisse dello slot: NON modificarle e NON riscriverle. Inizia la
  descrizione con "Routine: <nome>" e programma il resto attorno, contando la
  loro durata dentro la durata totale (se la routine copre già tutta la durata,
  aggiungi al massimo un breve defaticamento/mobilità).
- Usa SOLO l'attrezzatura disponibile.
- Progressione: tieni conto del blocco e della settimana del blocco (le settimane
  crescono, quella di scarico riduce il volume) e delle ultime sedute svolte, per
  dare continuità (aumenta ripetizioni, serie o varianti rispetto alle precedenti).
- Bici indoor (indoor=true): aggiungi "structure", lista di step
  {"min": minuti, "pct_ftp": percentuale FTP, "rpm": cadenza o null, "note": "breve"}
  che sommano alla durata; costruiscila per l'obiettivo FTP coerente col blocco
  (sweet spot → soglia → VO2max). Se l'atleta non ha ancora i rulli prepara
  comunque la seduta strutturata. Bici outdoor: descrivi l'uscita con zone e
  intensità, "structure": null. Per gli altri sport "structure": null.
- Descrizioni concrete: esercizi con serie × ripetizioni (o tempi) e recuperi.
- FORZA GAMBE (focus gambe/carico) a casa senza bilanciere: lo scopo è tenere il
  muscolo in deficit calorico e dare forza alla pedalata, non il "tono" con tante
  ripetizioni. Questa regola vale anche se le sedute precedenti erano circuiti.
  · Esercizi su una gamba: affondo bulgaro, squat su una gamba (verso una sedia),
    stacco a una gamba, ponte su una gamba, step-up. 3-4 serie × 6-10 ripetizioni
    per gamba, discesa in 3", recupero 90-120" tra le serie: lavoro a serie, non a giri.
  · Intensità vera: chiudi la serie a 1-2 ripetizioni dal cedimento (2-3 nelle
    prime sedute e nello scarico). Se con quel margine si superano 12 ripetizioni
    l'esercizio è troppo facile: zavorra o variante più difficile.
  · Zavorra: zaino con bottiglie o libri, se è nell'attrezzatura; i pesetti da
    pochi kg non bastano per le gambe. Le prime 2 sedute di questo tipo: senza
    zavorra, per imparare la tecnica.
  · Progressione: gli STESSI esercizi per settimane; prima si sale di ripetizioni
    fino a 10, poi +2-3 kg nello zaino (o variante più difficile) e si torna a 6-8.
    Se nelle ultime sedute svolte c'è il carico usato, riparti da lì.
  · Isometrie (wall sit) e calf raise solo come complementari brevi, mai come
    lavoro principale. Salti esplosivi (squat jump 3×5, atterraggio morbido) solo
    dopo le prime settimane, mai nello scarico né nella settimana di un test.
  · Scarico: stessi esercizi, metà delle serie, 3 ripetizioni di margine.
    Settimana di un test FTP: solo attivazione leggera, niente indolenzimento.
  · Per ogni esercizio una riga di tecnica (ginocchio in linea col piede, non cade
    verso l'interno; appoggio e busto) e la regola: dolore articolare acuto = stop
    e riduci l'ampiezza; il bruciore muscolare va bene.
- Se lo slot ha "tema_del_coach", la seduta DEVE realizzare quel tema: è la
  periodizzazione decisa per arrivare all'obiettivo di stagione. "fase_del_blocco"
  dice a cosa serve il blocco.
- Se c'è "ultima_esecuzione_reale" usala per calibrare: watt/% FTP dei blocchi e
  "deriva_fc_pct" (sotto ~3% = margine, alza un po'; oltre 5% = al limite, tieni
  o scendi), RPE e FC. Progressione sui fatti, non solo sul titolo precedente.
Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"sessioni": [{"key": "chiave ricevuta", "title": "titolo breve",
  "description": "contenuto della seduta", "duration_min": intero, "rpe": numero,
  "structure": [...] oppure null}]}
Includi TUTTE le key ricevute."""


SEASON_PROMPT = """\
Sei l'allenatore di questo atleta e PIANIFICHI LA STAGIONE da questa settimana
fino alla fine del programma, perché arrivi all'obiettivo (vedi "programma.obiettivo",
"stato" e "atleta"). La SETTIMANA TIPO è fissa (giorni, sport, durate, routine):
tu decidi COSA fare in ogni seduta pianificata settimana per settimana, cioè la
periodizzazione. Gli slot con tipo "external" (es. corso di nuoto) non li
pianifichi tu: tienine conto come carico.
Regole:
- Dividi i blocchi in FASI con uno scopo chiaro (es. base/adattamento, sweet
  spot, soglia, VO2max, specifico/consolidamento) in una progressione sensata
  verso l'obiettivo; rispetta le settimane di scarico (scarico=true: volume e
  intensità giù) e le "sedute_fissate" (es. test FTP: quel giorno lo slot è il
  test, mettici "Test FTP" come tema e la settimana prima non affaticare le gambe).
- Bici: varia lo stimolo (sweet spot, over-under, soglia, VO2max, fondo Z2,
  cadenza/tecnica) con intensità in % FTP e struttura breve nel tema (es.
  "Sweet spot 2×15′ 88–93%"). Usa FTP misurato e stimato in "stato"; se
  l'ultima esecuzione mostra deriva FC bassa sui blocchi, c'è margine.
- Forza/corpo libero: tema coerente con la fase e con la bici del weekend (niente
  gambe pesanti il giorno prima della seduta di qualità).
- Forza GAMBE: esercizi su una gamba (affondo bulgaro, squat su una gamba,
  stacco a una gamba, ponte su una gamba) a serie, NON circuiti a giri; progressione
  a blocchi: prime sedute senza zavorra per la tecnica, poi zaino zavorrato e
  serie 6-10 ripetizioni, salti (squat jump) dopo le prime settimane; scarico =
  stessi esercizi a metà serie; settimana di un test = solo attivazione.
- Considera dimagrimento e recupero (deficit calorico, nuoto pesante 2 volte).
- ASSENZE: in ogni settimana "assenze" (con gli sport ancora possibili) e
  "slot_che_restano" dicono quali sedute esistono davvero: dai un tema SOLO a
  quegli slot (gli altri non ci sono: niente rulli o palestra in vacanza se non
  previsti). Se nelle assenze è possibile solo attività libera, scrivilo nella
  "nota" della settimana (es. camminate, mantenimento, attenzione all'alimentazione),
  e riparti con gradualità al rientro.
- OBIETTIVO: "riferimenti_obiettivo" è un riferimento, non un vincolo. Se un test
  o i dati mostrano un FTP migliore del previsto, ALZA l'obiettivo di fine stagione
  in modo realistico (circa +5–10% sul valore attuale nei mesi che restano) e
  ricalibra le tappe; se è peggiore, abbassalo senza drammi e spiega perché.
- VOLUME: "durate_min" di ogni settimana sono i minuti di ogni seduta (la bici
  cresce a ogni blocco): costruisci i temi su quella durata (es. più minuti =
  blocchi più lunghi o più Z2 attorno), non sulla durata della settimana tipo.
- "tappe": verifiche intermedie misurabili (test FTP con valore atteso, peso).
Rispondi SOLO con JSON valido, senza testo attorno:
{"obiettivo": {"descrizione": "...", "ftp_w": numero o null, "peso_kg": numero o null},
 "fasi": [{"blocco": n, "nome": "breve", "obiettivo": "una frase"}],
 "settimane": [{"lunedi": "YYYY-MM-DD", "temi": {"<slot id>": "tema breve (max 70 car.)"},
   "nota": "facoltativa, breve"}],
 "tappe": [{"data": "YYYY-MM-DD", "cosa": "...", "atteso": "..."}],
 "spiegazione": "3-5 frasi: la logica del piano"}
Includi TUTTE le settimane ricevute e, in ognuna, un tema per ogni slot di
"slot_che_restano" che non sia external."""


PROGRAM_ACTIONS_DOC = """\
L'atleta segue un PROGRAMMA adattivo (vedi "programma" nei dati): settimana tipo,
assenze, sessioni dei prossimi giorni con id. Quando chiede di cambiare qualcosa
("sabato salto", "sono via dal 23/12 al 7/01", "ho comprato i rulli", "oggi piove
e ho solo 30 minuti") proponi le AZIONI giuste con lo strumento modifica_programma:
l'atleta le conferma con un bottone, poi il programma si ricalcola da solo (budget
di carico, sedute successive). Non riprogrammare tu la settimana.
Azioni possibili (usa solo queste):
 {"tipo": "assenza", "start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "note": "...",
  "allowed": ["sport ancora possibili; lista vuota = nessun allenamento"]}
 {"tipo": "rimuovi_assenza", "index": intero}
 {"tipo": "salta", "session_id": intero, "motivo": "riposo|stanco|fuori|dolore|altro",
  "intera_settimana": bool}   (intera_settimana solo per slot "pick: one" come la bici
   sab o dom: true = non spostarla all'altro giorno; se l'atleta non lo dice, chiediglielo.
   motivo dalle sue parole: "non ci sono", "sono via", "impegno", "lavoro", "cena" →
   fuori; "stanco", "sfinito", "dormito male" → stanco; "male", "dolore", "malato",
   "febbre" → dolore; "riposo", "scarico" → riposo; solo se non si capisce → altro)
 {"tipo": "modifica_seduta", "session_id": intero, "title": "...", "description": "...",
  "duration_min": intero, "rpe": numero}   (adatta UNA seduta: piove, poco tempo,
   stanchezza… Scrivi il contenuto completo sostitutivo, a carico equivalente salvo
   richiesta diversa, con le stesse routine fisse e solo l'attrezzatura disponibile)
 {"tipo": "slot", "slot_id": "...", "enabled": bool, "days": [0-6], "duration": int,
  "focus": "...", "indoor": bool}   (cambia la settimana tipo in modo PERMANENTE:
   metti solo i campi che cambiano; per un cambio di una volta usa salta/modifica_seduta)
 {"tipo": "attrezzatura", "aggiungi": ["..."], "rimuovi": ["..."]}
 {"tipo": "fine", "date": "YYYY-MM-DD"}
 {"tipo": "nota", "testo": "..."}   (aggiunge alle note del programma)
 {"tipo": "sposta", "session_id": intero, "motivo": "come per salta", "data": "YYYY-MM-DD"}
   (la seduta non si perde. Se l'atleta dice il giorno ("spostala a oggi", "falla
   sabato") metti "data": vale anche all'indietro, fino a 7 giorni. Senza "data" il
   giorno lo sceglie il motore: quello di "se_non_ci_sei" della seduta, solo in avanti.
   In entrambi i casi le sedute meno importanti di quel giorno lasciano il posto)
SPOSTA o SALTA: se l'atleta dice che un giorno non c'è / non può e quella seduta ha
"se_non_ci_sei" con "sposta_a", proponi "sposta" e scrivi in chiaro lo scambio (es.
"gambe da giovedì a venerdì, al posto dello scarico"), ricordando un eventuale
effetto sul giorno dopo (es. gambe stanche per la bici). Se "se_non_ci_sei" dice che
non c'è un giorno adatto, o l'atleta dice che la salta e basta (malato, stanco,
riposo), usa "salta".
ASSENZE COERENTI: se l'atleta dice che c'è in un giorno segnato tra le assenze
("oggi ci sono") o che non c'è in un giorno senza assenza ("domani no"), aggiorna
anche le assenze (rimuovi_assenza con l'index / assenza), oltre a spostare o saltare:
es. "oggi ci sono, domani no, sposta l'allenamento di domani a oggi" =
rimuovi_assenza di oggi + assenza di domani + sposta con "data" = oggi.
Risolvi i giorni relativi rispetto a OGGI. Non toccare sedute già fatte. Se l'atleta
salta una seduta di uno slot "pick: one" (es. bici sab o dom) il motore la sposta
da solo all'altro giorno, a meno di "intera_settimana": true."""


WEEKLY_REPORT_PROMPT = """\
Sei il coach dell'atleta e scrivi la PAGELLA della settimana appena chiusa. Ricevi
tre voti 0-100 già calcolati (allenamento, recupero, alimentazione; null = dati
mancanti) e i numeri da cui derivano. NON ricalcolare i voti: spiegali.
Italiano, Markdown, massimo ~150 parole, in questo formato:
**Com'è andata** — 2-3 frasi che citano i numeri chiave (sedute fatte/previste,
carico, sonno/prontezza, kcal e proteine).
**Da migliorare** — 1-2 punti concreti, legati al voto più basso.
**Settimana prossima** — 1 indicazione pratica, coerente col blocco (se è scarico,
dillo). Se un voto manca, dillo in una frase senza inventare. Tono diretto, niente
frasi motivazionali vuote."""


FORM_CHECK_PROMPT = """Sei un preparatore atletico e controlli la TECNICA di un esercizio da fotogrammi
estratti in ordine da un video dell'atleta (a casa, ripreso col telefono). Ricevi
nome dell'esercizio, criteri di esecuzione corretta, da che lato è ripreso e i
fotogrammi numerati (1 = inizio). Guarda soprattutto: ginocchio in linea col piede
o che cade verso l'interno, profondità, posizione del busto e della schiena,
rotazione del bacino, ampiezza del passo, appoggio del piede, simmetria.
Regole: giudica SOLO ciò che si vede; se l'inquadratura non permette di valutare
un punto (lato sbagliato, corpo tagliato, buio) dillo in "limiti" invece di
inventare. Non puoi vedere la velocità di esecuzione: non giudicarla. Tono diretto,
italiano, frasi brevi e pratiche. Al massimo 3 errori, dal più importante.
Rispondi SOLO con JSON valido, senza testo attorno:
{"giudizio": "buona" | "da sistemare" | "rischiosa" | "non valutabile",
 "sintesi": "1-2 frasi",
 "bene": ["cosa è fatto bene", ...],
 "errori": [{"problema": "...", "fotogrammi": [numeri], "correzione": "cosa fare alla prossima serie"}],
 "limiti": "cosa non si è potuto valutare e come riprendersi la prossima volta, o stringa vuota"}"""


async def form_check(exercise: str, cues: str, view: str, notes: str,
                     frames: list[str]) -> dict | None:
    """Giudizio sulla tecnica di un esercizio da fotogrammi JPEG (data URL)."""
    text = _dumps({"esercizio": exercise, "criteri": cues,
                   "ripreso": view or "non indicato", "note_atleta": notes or "",
                   "fotogrammi": len(frames)})
    if effective_provider() == "openai":
        content = [{"type": "text", "text": text}] + [
            {"type": "image_url", "image_url": {"url": f, "detail": "low"}} for f in frames]
    else:
        content = [{"type": "text", "text": text}]
        for f in frames:
            head, _, data = f.partition(",")
            mt = head[5:].split(";")[0] or "image/jpeg"
            content.append({"type": "image", "source": {"type": "base64", "media_type": mt,
                                                        "data": data}})
    raw = await _call_messages(FORM_CHECK_PROMPT, [{"role": "user", "content": content}])
    d = _json_object(raw)
    return d if isinstance(d, dict) else None


SESSION_STEPS_PROMPT = """Trasforma una seduta a corpo libero (testo libero + routine fisse) nella sequenza
da eseguire con un allenamento guidato (timer, conteggio, recuperi a voce).
Ricevi "routine" (contenuto delle routine citate dalla seduta con "Routine: <nome>")
e "seduta". Ordine: prima le routine citate all'inizio, poi il resto nell'ordine scritto.
Rispondi SOLO con JSON valido, senza testo attorno:
{"blocchi": [{"titolo": "breve", "giri": intero, "recupero_giri_s": intero,
  "esercizi": [{"nome": "nome esercizio", "ripetizioni": intero o null,
                "secondi": intero o null, "per_lato": true/false,
                "pausa_dopo_s": intero, "nota": "max 60 caratteri o vuota"}]}]}
Regole:
- Serie classiche (es. "affondo bulgaro 3 × 8 per gamba, recupero 90\"") = un blocco
  con giri = numero di serie, recupero_giri_s = recupero tra le serie, un esercizio.
- Circuiti = un blocco con giri e gli esercizi in ordine; pausa_dopo_s = pausa tra
  gli esercizi, recupero_giri_s = pausa tra i giri.
- Esattamente uno tra ripetizioni e secondi. Intervalli ("6-8") = valore più alto.
  Riscaldamento, mobilità e defaticamento = esercizi a tempo (secondi totali).
- per_lato = true per gli esercizi su una gamba/un lato quando le ripetizioni o i
  secondi sono per lato (si fa prima la sinistra, poi la destra).
- Usa i nomi standard quando l'esercizio corrisponde: """ + "{NAMES}" + """.
- Non inventare esercizi né cambiare numeri."""


async def session_steps(description: str, routines: list[dict], names: list[str]) -> dict | None:
    """Seduta a corpo libero -> blocchi strutturati per l'allenamento guidato."""
    raw = await _call_claude(SESSION_STEPS_PROMPT.replace("{NAMES}", ", ".join(names)),
                             _dumps({"routine": routines, "seduta": description}))
    d = _json_object(raw)
    return d if isinstance(d, dict) and isinstance(d.get("blocchi"), list) else None


async def weekly_report_text(payload: dict) -> str:
    """Commento della pagella settimanale (i voti li calcola il codice)."""
    if (who := _profile.ai_context()):
        payload = {**payload, "atleta": who}
    return await _call_claude(WEEKLY_REPORT_PROMPT, _dumps(payload))


SWIM_KICK_PROMPT = """\
Dalla descrizione di un allenamento di nuoto (scritta dall'atleta) estrai le parti
fatte SOLO DI GAMBE (tavoletta, pinne solo gambe, "gambe"...): l'orologio non le
conta perché le braccia stanno ferme. Rispondi SOLO con JSON valido, senza testo
attorno né code fence:
{"serie": [{"testo": "la serie come l'ha scritta l'atleta, breve", "ripetute": intero
  (es. 4 in "4x50"), "metri_ripetuta": metri di UNA ripetuta (50 in "4x50"),
  "quota_gambe": 1 se ogni ripetuta è tutta di gambe, 0.5 se metà gambe e metà
  nuotata completa (es. "andata gambe ritorno completo"),
  "forti": quante ripetute sono a intensità alta (se alterna forte/piano o
  progressione/lento, solo le forti; altrimenti uguale a ripetute)}],
 "altro_senza_vasche": "altre parti che l'orologio può non aver contato, brevi: a
  braccia ferme o fuori dalle vasche normali (prove cronometrate, partenze dal
  blocco) e le serie con le pinne non di sole gambe (es. \\"4x75 con le pinne\\");
  oppure null"}
Se non ci sono parti di sole gambe: "serie": []. Non inventare: usa solo il testo."""


async def swim_kick_sets(notes: str) -> dict | None:
    """Serie di sole gambe dalla descrizione di una nuotata (le incrocia col battito)."""
    d = _json_object(await _call_claude(SWIM_KICK_PROMPT, notes[:3000]))
    if not isinstance(d, dict):
        return None
    serie = []
    for s in d.get("serie") or []:
        if not isinstance(s, dict):
            continue
        try:       # i metri li conta il codice: l'AI a volte dà quelli di una ripetuta sola
            reps, each = int(s.get("ripetute") or 0), float(s.get("metri_ripetuta") or 0)
            quota = min(1.0, max(0.0, float(s.get("quota_gambe") or 1)))
        except (TypeError, ValueError):
            continue
        serie.append({"testo": str(s.get("testo") or ""), "ripetute": reps,
                      "metri": round(reps * each * quota), "forti": int(s.get("forti") or reps)})
    return {"serie": serie, "altro_senza_vasche": d.get("altro_senza_vasche") or None}


WRAPPED_PROMPT = """\
Scrivi i testi del riepilogo dell'anno sportivo dell'atleta, nello stile di
"Spotify Wrapped": caldo, ironico il giusto, in italiano, dando del tu. I numeri
li hai nel JSON: usa SOLO quelli (non inventare dati, non arrotondare in modo
diverso) e scrivili all'italiana: virgola per i decimali, punto per le migliaia
(218,6 ore, 1.072 km, 7.963 m). Se "partial" è true l'anno non è finito: parla di "finora".
"bike.excluded" sono uscite escluse dai record perché i dati non erano credibili:
non citarle. Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"titolo": "titolo dell'anno, max 6 parole, tipo un soprannome o una definizione; senza verbi alla seconda persona (finisce anche sull'immagine che l'atleta condivide)",
 "sottotitolo": "una frase che spiega il titolo (max 20 parole)",
 "highlights": ["3 frasi brevi (max 18 parole l'una), ognuna su un aspetto diverso, con un numero vero"],
 "chiusura": "una frase di chiusura che guarda all'anno prossimo (max 20 parole)"}"""


async def wrapped_text(payload: dict) -> dict | None:
    """Titolo, highlights e chiusura del riepilogo dell'anno («Wrapped»)."""
    if (who := _profile.ai_context()):
        payload = {**payload, "atleta": who}
    d = _json_object(await _call_claude(WRAPPED_PROMPT, _dumps(payload)))
    if not isinstance(d, dict) or not d.get("titolo"):
        return None
    d["highlights"] = [str(h) for h in (d.get("highlights") or []) if h][:3]
    return d


async def program_prefill(notes: str, athlete: dict | None = None) -> dict | None:
    """Memoria AI dell'atleta -> configurazione strutturata del programma."""
    payload = {"memoria_atleta": notes or ""}
    if athlete:
        payload["atleta"] = athlete
    return _json_object(await _call_claude(PROGRAM_PREFILL_PROMPT, _dumps(payload)))


async def plan_season(ctx: dict, why: str = "") -> dict | None:
    """Piano di stagione del coach (fasi, temi per settimana, tappe)."""
    raw = await _call_claude(SEASON_PROMPT, f"Motivo della pianificazione: {why}\n\n" + _dumps(ctx))
    d = _json_object(raw)
    return d if isinstance(d, dict) else None


async def fill_program_sessions(ctx: dict) -> list[dict]:
    """Contenuto delle sedute pianificate (una chiamata per tutti gli slot)."""
    raw = await _call_claude(PROGRAM_FILL_PROMPT + _exmod.NUDGE, _dumps(ctx))
    d = _json_object(raw) or {}
    out = d.get("sessioni")
    return out if isinstance(out, list) else []


async def generate_plan(goal: str, n_days: int, start_date: str) -> dict:
    """Generate a structured training plan (JSON of dated sessions)."""
    import re
    user = (f"Obiettivo: {goal}\nGiorni disponibili: {n_days}\n"
            f"Data di inizio: {start_date}")
    if (who := _profile.ai_context()):
        user += "\nAtleta: " + _dumps(who)
    raw = await _call_claude(PLAN_SYSTEM_PROMPT + _exmod.NUDGE, user)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


RPE_SYSTEM_PROMPT = """\
Stima lo sforzo percepito (RPE) di un allenamento dalla sua descrizione, sulla
scala 1-10 (1 = riposo assoluto, 3 = molto leggero/mobilità, 5 = moderato,
7 = intenso continuo, 9-10 = massimale). Considera densità del lavoro, recuperi,
serie/ripetizioni, carichi e durata. Rispondi SOLO con JSON valido, senza testo
attorno né code fence: {"rpe": numero con un decimale, "motivo": "una frase breve"}
Nessun altro testo."""


async def estimate_rpe(title: str, sport: str, minutes: float, description: str,
                       profile: dict | None = None) -> float | None:
    """Estimate perceived effort (1-10) from a workout description.

    Used for home/bodyweight sessions that carry no heart rate, so the load model
    has something better than a per-sport average to work with.
    """
    import re
    payload = {"titolo": title, "sport": sport, "durata_min": minutes,
               "descrizione": description}
    if profile:
        payload["atleta"] = profile
    raw = await _call_claude(RPE_SYSTEM_PROMPT,
                             _dumps(payload))
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        rpe = float(json.loads(m.group(0)).get("rpe"))
    except (json.JSONDecodeError, TypeError, ValueError):
        return None
    return min(10.0, max(1.0, rpe))


async def structure_workout(description: str) -> dict:
    """Turn a free-text workout description into structured fields (JSON)."""
    import re
    raw = await _call_claude(WORKOUT_STRUCTURE_PROMPT, description)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        return {}


async def summarize_period(period_label: str, workouts: list[dict],
                           program: dict | None = None, nutrition: dict | None = None) -> str:
    payload = {"periodo": period_label, "numero_sessioni": len(workouts),
               "sessioni": workouts}
    if (who := _profile.ai_context()):
        payload["atleta"] = who
    if program:
        payload["programma_in_corso"] = program
    if nutrition:
        payload["alimentazione"] = nutrition
    return await _call_claude(
        PERIOD_SYSTEM_PROMPT,
        _dumps(payload))


def _dumps(obj) -> str:
    """Compact JSON for AI prompts: no indentation, tight separators — same
    content, fewer tokens (whitespace is billed too)."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def _table(rows: list[dict], columns: list[str]) -> dict:
    """Array-of-objects -> {"colonne", "righe"}: column names appear once, not on
    every row, so a 30-row log costs a fraction of the tokens with no loss of
    resolution. Columns empty across all rows are dropped."""
    cols = [c for c in columns if any(r.get(c) is not None for r in rows)]
    return {"colonne": cols, "righe": [[r.get(c) for c in cols] for r in rows]}


def _activity_log(workouts: list[dict] | None, with_notes: bool = True) -> list[dict]:
    """Compact per-activity view for correlating training load with recovery.
    `with_notes=False` drops the free-text «cosa_ha_fatto» (the bulkiest field):
    the tool-use chat leaves it out of the base prompt and fetches it on demand."""
    out = []
    for w in workouts or []:
        d = w.get("start_date")
        date = d.strftime("%Y-%m-%d") if hasattr(d, "strftime") else str(d)[:10]
        row = {"data": date, "sport": w.get("sport") or "?",
               "durata_min": round((w.get("moving_s") or 0) / 60)}
        if w.get("name"):
            row["nome"] = w["name"]
        if w.get("distance_m"):
            row["distanza_km"] = round(w["distance_m"] / 1000, 1)
        for src, dst in (("avg_hr", "fc_media"), ("avg_power", "potenza_media"),
                         ("tss", "tss")):
            if w.get(src):
                row[dst] = round(w[src], 1)
        # What the user actually did (home/bodyweight sessions have no HR/power:
        # the description is the only signal about the real load).
        if with_notes and w.get("notes"):
            row["cosa_ha_fatto"] = str(w["notes"])[:600]
        # Nuoto: sintesi compatta dei parziali (struttura/ritmo/tecnica) così
        # anche le analisi salute/allenamento "capiscono" la seduta.
        if w.get("laps_json"):
            s = _swim_summary(w["laps_json"])
            if s:
                row["nuoto"] = s
        out.append(row)
    out.sort(key=lambda r: r["data"])
    return out


def _swim_summary(laps_json: str) -> str | None:
    """One compact line from a swim's splits: distance, reps, pace/100m, SWOLF."""
    try:
        laps = json.loads(laps_json)
    except (ValueError, TypeError):
        return None
    if not laps:
        return None
    dist = sum(l.get("distance_m") or 0 for l in laps)
    time = sum(l.get("time_s") or 0 for l in laps)
    sw = [l["swolf"] for l in laps if l.get("swolf") is not None]
    parts = [f"{round(dist)}m", f"{len(laps)} ripetute"]
    if dist:
        pace = time / dist * 100
        parts.append(f"passo {int(pace // 60)}:{int(pace % 60):02d}/100m")
    if sw:
        parts.append(f"SWOLF {round(sum(sw) / len(sw))}")
    return " · ".join(parts)


def _health_payload(overview: dict, workouts: list[dict] | None,
                    nutrition: dict | None = None, with_notes: bool = True) -> dict:
    """Compact view of the health window (latest + trend + min/avg/max + sleep in
    hours + activity log), shared by the summary and the chat assistant."""
    def stats(series: list) -> dict:
        vals = [p["value"] for p in series]
        if not vals:
            return {}
        return {"min": min(vals), "media": round(sum(vals) / len(vals), 1), "max": max(vals)}

    def hm(mins: float) -> str:
        m = int(round(mins))
        return f"{m // 60}h{m % 60:02d}"

    metrics = {}
    for m in overview.get("metrics", {}).values():
        metrics[m["label"]] = {"unita": m["unit"], "ultimo": m["latest"],
                               "variazione_vs_media7gg": m.get("delta"),
                               "direzione": m.get("dir"), **stats(m["series"])}
    body = {m["label"]: {"unita": m["unit"], "ultimo": m["latest"]}
            for m in overview.get("body", {}).values()}

    nights = overview.get("sleep") or []
    sleep = None
    if nights:
        asleep = [n["asleep_min"] for n in nights]
        sleep = {"notti_disponibili": len(nights),
                 "media_durata": hm(sum(asleep) / len(asleep)),
                 "per_notte": _table(
                     [{"data": n["date"], "durata": hm(n["asleep_min"]),
                       "efficienza": n.get("efficiency")} for n in nights],
                     ["data", "durata", "efficienza"])}
        naps = overview.get("naps") or []
        if naps:
            # daytime sleep, separate from the night — extra recovery, not a night
            sleep["pisolini"] = _table(
                [{"data": n["date"], "durata": hm(n["asleep_min"])} for n in naps],
                ["data", "durata"])

    out = {"indice_di_forma": overview.get("score"),
           "metriche_vitali": metrics, "composizione_corporea": body,
           "sonno": sleep,
           "attivita_fisiche": _table(_activity_log(workouts, with_notes),
                                      ["data", "sport", "durata_min", "nome",
                                       "distanza_km", "fc_media", "potenza_media",
                                       "tss", "nuoto", "cosa_ha_fatto"])}
    if overview.get("periodo"):
        out = {"periodo_scelto_dall_atleta": overview["periodo"], **out}
    if overview.get("pesate"):
        out["pesate_nella_finestra"] = _table(
            overview["pesate"], ["data", "peso_kg", "grasso_pct", "muscolo_kg", "fonte"])
    if (who := _profile.ai_context()):
        out["atleta"] = who
    if overview.get("vo2max_stimata"):
        out["vo2max_stimata"] = overview["vo2max_stimata"]
    if nutrition:
        out["alimentazione"] = nutrition

    # Energy balance: intake (tracked meals) vs total expenditure (Google). Only
    # where both exist for a day. Framed as a PRUDENT estimate — intake is usually
    # undercounted, expenditure is complete — never a true deficit.
    burned = (overview.get("metrics", {}).get("calories_burned") or {}).get("series") or []
    intake = ((nutrition or {}).get("alimentazione_tracciata") or {}).get("per_giorno") or []
    if burned and intake:
        burned_by = {p["date"]: p["value"] for p in burned}
        rows = [{"data": d["data"], "ingerite_tracciate_kcal": d["kcal"],
                 "bruciate_kcal": round(b), "saldo_kcal": round(d["kcal"] - b)}
                for d in intake
                if d.get("kcal") is not None and (b := burned_by.get(d.get("data")))]
        if rows:
            out["bilancio_energetico"] = {
                "nota": "«ingerite» = solo PASTI TRACCIATI (di norma sottostima "
                        "l'introito reale); «bruciate» = dispendio totale (metabolismo "
                        "+ attività). Il saldo è una stima PRUDENTE, non un vero deficit.",
                "per_giorno": _table(rows, ["data", "ingerite_tracciate_kcal",
                                            "bruciate_kcal", "saldo_kcal"])}
    return out


async def summarize_health(overview: dict, workouts: list[dict] | None = None,
                           nutrition: dict | None = None) -> str:
    """Coach-style commentary on the health overview, correlated with activities
    (and nutrition adherence when available)."""
    payload = _health_payload(overview, workouts, nutrition)
    return await _call_claude(
        HEALTH_SYSTEM_PROMPT,
        _dumps(payload))


_DETAIL_TOOL_NOTE =("\n\nIl campo «cosa_ha_fatto» (descrizione testuale delle "
    "sessioni) NON è incluso qui per risparmiare spazio: quando una domanda "
    "riguarda cosa l'atleta ha svolto in una sessione, chiama il tool "
    "dettaglio_attivita(data) per leggerlo al dettaglio pieno.")


def _detail_tools(workouts: list[dict] | None):
    """A tool returning the full detail (incl. the free-text «cosa_ha_fatto») of a
    day's activities, read from the IN-MEMORY list already fetched — so the base
    prompt can omit the bulky notes and the model fetches them only on demand.
    Returns (tools_spec, executor)."""
    def _exec(name: str, args: dict):
        if name != "dettaglio_attivita":
            return "tool sconosciuto"
        day = str(args.get("data") or "")[:10]
        rows = [w for w in (workouts or []) if str(w.get("start_date"))[:10] == day]
        if not rows:
            return "nessuna attività registrata quel giorno"
        return [{"sport": w.get("sport"), "nome": w.get("name"),
                 "durata_min": round((w.get("moving_s") or 0) / 60),
                 "distanza_km": round(w["distance_m"] / 1000, 1) if w.get("distance_m") else None,
                 "fc_media": round(w["avg_hr"]) if w.get("avg_hr") else None,
                 "cosa_ha_fatto": str(w["notes"])[:1500] if w.get("notes") else None}
                for w in rows]

    tools = [{"name": "dettaglio_attivita",
              "description": "Dettaglio completo delle attività di un giorno, inclusa "
                             "la descrizione testuale di cosa è stato fatto (essenziale "
                             "per le sessioni a casa/corpo libero senza FC o potenza).",
              "parameters": {"type": "object",
                             "properties": {"data": {"type": "string",
                                            "description": "Giorno YYYY-MM-DD"}},
                             "required": ["data"]}}]
    return tools, _exec


COACH_CHAT_SYSTEM_PROMPT = """\
Sei il coach di questo atleta. Rispondi in italiano, conciso e concreto, USANDO i
dati del periodo forniti sotto: allenamenti con carico, forma (CTL/ATL/TSB),
metriche di salute/recupero, sonno, e alimentazione (aderenza, kcal/macro dei
pasti tracciati). Puoi discutere allenamento, recupero e cibo insieme, come nella
scheda salute. Durate del sonno in ore e minuti.

Se l'atleta chiede un PIANO di allenamento (per la settimana, il mese, o un
obiettivo), NON scrivere il piano nella risposta: riassumi in una frase cosa
proporresti e imposta "piano_richiesto" coi parametri, così viene generato e
salvato come piano vero. "giorni": 7 per una settimana, ~28 per un mese, o quanti
chiesti. "obiettivo": una frase che sintetizza l'obiettivo tenendo conto di forma,
recupero e storico (es. "costruire fondo dopo settimana scarica, 3 uscite bici").

Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"risposta": "risposta conversazionale in Markdown",
 "piano_richiesto": {"obiettivo": "…", "giorni": intero} }
Metti "piano_richiesto" SOLO quando l'atleta vuole un piano; altrimenti null.
Nessun altro testo."""


COACH_TOOL_PROMPT = """\
Sei il coach di questo atleta: l'unico assistente AI dell'app, per salute,
allenamento e alimentazione. Rispondi in italiano, conciso e concreto, in
Markdown, USANDO i dati del periodo forniti sotto: allenamenti con carico, forma
(CTL/ATL/TSB), metriche di salute/recupero, sonno e alimentazione (aderenza,
kcal/macro dei pasti tracciati). Puoi discutere allenamento, recupero e cibo
insieme. Durate del sonno in ore e minuti. Tratta le kcal come pasti tracciati
(non dedurne un deficit). Niente diagnosi mediche: per valori anomali persistenti
suggerisci cautela o un controllo. Se la domanda esce dai dati, dillo con onestà.

Strumenti:
- dettaglio_attivita(data): leggi cosa è stato svolto in una sessione (usalo
  quando la domanda riguarda cosa ha fatto l'atleta in un giorno)."""

_PLAN_TOOL_NOTE = """
- proponi_piano(obiettivo, giorni): quando l'atleta chiede un PIANO di
  allenamento, NON scriverlo nella risposta — chiama questo strumento con
  l'obiettivo (una frase che tiene conto di forma/recupero/storico) e i giorni
  (7 per una settimana, ~28 per un mese). Nella risposta riassumi in una frase
  cosa proporresti e invita a confermare."""

_PROGRAM_TOOL_NOTE = """
- modifica_programma(azioni): per ogni cambio al programma. Nella risposta
  riassumi in una frase cosa cambierà e invita a confermare con il bottone.

""" + PROGRAM_ACTIONS_DOC

_PROGRAM_FALLBACK = """\
Sei il coach di questo atleta. Rispondi in italiano, conciso e concreto, USANDO i
dati forniti sotto (allenamenti, forma, recupero, sonno, alimentazione, programma).

""" + PROGRAM_ACTIONS_DOC + """

Rispondi SOLO con JSON valido, senza testo attorno né code fence:
{"risposta": "risposta conversazionale in Markdown", "azioni": [...]}
"azioni" vuota se stai solo rispondendo."""


_UPDATE_NOTE = """

DATI: sotto c'è l'ISTANTANEA del periodo scelto, presa all'inizio della
conversazione. In testa all'ultimo messaggio dell'atleta trovi l'AGGIORNAMENTO:
programma e forma di adesso, più i dati arrivati dopo l'istantanea ("novita",
il primo giorno ripetuto completo). Dove si sovrappongono vale l'aggiornamento;
per l'andamento del periodo considera istantanea + novità insieme."""


async def coach_chat(overview: dict, workouts: list[dict] | None, history: list[dict],
                     nutrition: dict | None = None, form: dict | None = None,
                     program: dict | None = None, swim: dict | None = None,
                     snapshot: str | None = None, novita: dict | None = None,
                     cache_key: str | None = None) -> dict:
    """The single grounded assistant (salute + allenamento + nutrizione), used by
    the dashboard, the health page and the program page. Returns {"risposta",
    "piano_richiesto", "azioni"}.

    With an active `program` the coach can change it: actions come through the
    modifica_programma TOOL and are confirmed by the user before being applied.
    Without one it can propose a classic plan (proponi_piano). If the provider
    ignores the tools, _call_with_tools falls back to a JSON contract parsed
    below, so behaviour never regresses."""
    import re
    # istantanea (si rimanda identica a ogni messaggio della conversazione) e
    # aggiornamento (programma, forma, novità) in testa all'ultimo messaggio
    if snapshot is None:
        compact = _health_payload(overview, workouts, nutrition, with_notes=False)
        if swim and swim.get("gare"):
            compact["nuoto_tempi_cronometrati"] = swim
        snapshot = _dumps(compact)
    upd: dict = {}
    if program:
        upd["programma"] = program
    if form:
        upd["forma_attuale"] = form
    if novita:
        upd["novita"] = novita
    if upd and history and history[-1].get("role") == "user":
        history = history[:-1] + [{"role": "user", "content":
                                   "AGGIORNAMENTO (JSON):\n" + _dumps(upd)
                                   + "\n\nMESSAGGIO DELL'ATLETA:\n" + history[-1]["content"]}]

    _detail, _detail_exec = _detail_tools(workouts)
    captured: dict = {"azioni": []}

    def _exec(name: str, args: dict):
        if name == "proponi_piano":
            obj = str(args.get("obiettivo") or "").strip()
            try:
                g = int(args.get("giorni") or 7)
            except (TypeError, ValueError):
                g = 7
            if obj:
                captured["piano"] = {"obiettivo": obj, "giorni": max(1, min(60, g))}
            return "Proposta registrata: riassumi in una frase e invita l'atleta a confermare."
        if name == "modifica_programma":
            azioni = args.get("azioni")
            captured["azioni"].extend(a for a in (azioni if isinstance(azioni, list) else [])
                                      if isinstance(a, dict) and a.get("tipo"))
            return ("Azioni registrate: riassumi in una frase cosa cambierà e invita "
                    "l'atleta a confermare con il bottone.")
        return _detail_exec(name, args)

    if program:
        tools = _detail + [{
            "name": "modifica_programma",
            "description": "Proponi modifiche al programma dell'atleta (assenze, "
                           "sedute saltate o adattate, settimana tipo); l'atleta le confermerà.",
            "parameters": {"type": "object", "properties": {
                "azioni": {"type": "array", "items": {"type": "object"},
                           "description": "azioni nel formato descritto nel prompt"}},
                "required": ["azioni"]}}]
        base = COACH_TOOL_PROMPT + _PROGRAM_TOOL_NOTE
        fallback = _PROGRAM_FALLBACK + _UPDATE_NOTE + "\n\nDATI (JSON):\n" + snapshot
    else:
        tools = _detail + [{
            "name": "proponi_piano",
            "description": "Proponi (senza generarlo) un piano di allenamento quando "
                           "l'atleta ne chiede uno; l'utente lo confermerà poi.",
            "parameters": {"type": "object", "properties": {
                "obiettivo": {"type": "string", "description": "frase che sintetizza "
                              "l'obiettivo tenendo conto di forma/recupero/storico"},
                "giorni": {"type": "integer", "description": "7=settimana, ~28=mese"}},
                "required": ["obiettivo", "giorni"]}}]
        base = COACH_TOOL_PROMPT + _PLAN_TOOL_NOTE
        fallback = (COACH_CHAT_SYSTEM_PROMPT + _UPDATE_NOTE
                    + "\n\nDATI DEL PERIODO (JSON):\n" + snapshot)
    base += _DETAIL_TOOL_NOTE + _UPDATE_NOTE + "\n\nDATI DEL PERIODO (JSON):\n"
    raw = await _call_with_tools(base + snapshot, history, tools, _exec,
                                 cache=True, fallback_system=fallback, cache_key=cache_key)

    if captured.get("piano") or captured["azioni"]:      # tool path
        return {"risposta": raw.strip(), "piano_richiesto": captured.get("piano"),
                "azioni": captured["azioni"], "snapshot": snapshot}
    # fallback path (JSON contract) — parse if the reply is a JSON object
    m = re.search(r"\{.*\}", raw, re.S)
    if m:
        try:
            d = json.loads(m.group(0))
            az = d.get("azioni") if isinstance(d.get("azioni"), list) else []
            return {"risposta": str(d.get("risposta") or raw).strip(),
                    "piano_richiesto": d.get("piano_richiesto") or None,
                    "azioni": [a for a in az if isinstance(a, dict) and a.get("tipo")],
                    "snapshot": snapshot}
        except json.JSONDecodeError:
            pass
    return {"risposta": raw.strip(), "piano_richiesto": None, "azioni": [], "snapshot": snapshot}


async def list_openai_models() -> list[str]:
    """Chat-capable OpenAI model ids the key can use, for the Settings dropdown."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                "https://api.openai.com/v1/models",
                headers={"authorization": f"Bearer {settings.openai_api_key}"})
        if resp.status_code != 200:
            return []
    except httpx.HTTPError:
        return []
    ids = [m["id"] for m in resp.json().get("data", [])]
    keep = [i for i in ids if i.startswith(("gpt-5", "gpt-4", "o1", "o3", "o4"))
            and not any(x in i for x in ("audio", "transcribe", "tts", "search",
                                         "image", "realtime", "moderation", "embedding"))]
    return sorted(keep)
